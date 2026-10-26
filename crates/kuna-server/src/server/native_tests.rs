//! Fixed fault scenarios using the real server and storage adapter, not a second cache.
//!
//! These tests own temporary files and loopback sockets. The deterministic gate skips them.
//! Run them with `cargo xtask native`. Tests inject only syscall outcomes, not Core policy,
//! recovery or request order. The Python fixture checks external HTTP and client behavior.

mod reads;

use std::{
    fs,
    net::Shutdown,
    os::unix::fs::{FileExt as _, MetadataExt as _},
    path::PathBuf,
    sync::atomic::{AtomicU64, Ordering},
};

use kuna_core::{Config, EntryId};
use kuna_engine::{AppliedLifecycle, AppliedWrite};

use super::*;
use crate::{
    files::faults::{self, Faults},
    inspection::ConnectionPhase,
};

static DIRECTORY_SEQUENCE: AtomicU64 = AtomicU64::new(0);

struct OwnedDirectory(PathBuf);

struct Fixture {
    server: Server,
    directory: OwnedDirectory,
}

impl OwnedDirectory {
    fn new() -> Self {
        let sequence = DIRECTORY_SEQUENCE.fetch_add(1, Ordering::Relaxed);
        let path =
            std::env::temp_dir().join(format!("kuna-native-{}-{sequence}", std::process::id()));

        // Refuse an existing path so cleanup cannot remove another test run's files.
        fs::create_dir(&path).unwrap();
        Self(path)
    }
}

impl Drop for OwnedDirectory {
    fn drop(&mut self) {
        fs::remove_dir_all(&self.0).unwrap();
    }
}

impl Fixture {
    fn new(disk_bytes_max: u64) -> Self {
        let directory = OwnedDirectory::new();
        let storage = Files::open(&directory.0).unwrap();
        let engine = Engine::new(
            Config {
                disk_bytes_max,
                entries_max: 4,
                uploads_max: 2,
                readers_max: 2,
            },
            Limits::default(),
        )
        .unwrap();

        Self {
            server: Server {
                engine,
                storage,
                started: Instant::now(),
                cleanup_cursor: 0,
                event_position: 0,
                io_failure_count: 0,
                last_io_failure: None,
            },
            directory,
        }
    }

    fn open_read(&mut self) -> kuna_engine::PinnedRead<fs::File> {
        let job = self.server.engine.prepare_read(key()).unwrap().unwrap();

        let completion = self
            .server
            .execute_job(job, |job, storage| {
                job.open(|value| storage.open_value(value))
            })
            .unwrap();
        self.server
            .engine
            .apply_read(completion, &mut [])
            .unwrap()
            .read
            .unwrap()
    }

    fn put(&mut self, body: &[u8]) -> EntryId {
        let (mut connection, _peer) = connected_pair();
        self.server
            .begin_upload(
                connection.request.as_mut().unwrap(),
                &mut connection.buffer,
                key(),
                body.len() as u64,
                body,
            )
            .unwrap();
        assert!(connection.buffer.starts_with(b"HTTP/1.1 201 "));
        let entry = self.server.engine.lookup(key()).unwrap();
        self.server.close_connection(&mut connection).unwrap();
        entry
    }
}

fn key() -> Key {
    Key::object(&[b'a'; 64]).unwrap()
}

fn connected_pair() -> (Connection, TcpStream) {
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).unwrap();
    let peer = TcpStream::connect(listener.local_addr().unwrap()).unwrap();
    let (socket, _) = listener.accept().unwrap();
    socket.set_nonblocking(true).unwrap();
    let mut connection = Connection::new();
    connection.request = Some(Request::new(socket, REQUEST_LIFETIME_MS));
    (connection, peer)
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_connection_actions_keep_waiting_and_sending_open_until_close() {
    let mut fixture = Fixture::new(4096);
    let (mut connection, peer) = connected_pair();
    for events in [PollFlags::empty(), PollFlags::IN] {
        assert_eq!(
            fixture
                .server
                .step_connection(&mut connection, events, &[None; CONNECTION_COUNT])
                .unwrap(),
            ConnectionAction::KeepOpen,
        );
    }
    peer.shutdown(Shutdown::Write).unwrap();
    {
        let socket = &connection.request.as_ref().unwrap().socket;
        let mut poll_fds = [PollFd::new(socket, PollFlags::IN)];
        let timeout = Timespec { tv_sec: 1, tv_nsec: 0 };
        assert_eq!(poll(&mut poll_fds, Some(&timeout)).unwrap(), 1);
        assert!(poll_fds[0].revents().contains(PollFlags::IN));
    }
    assert_eq!(
        fixture
            .server
            .step_connection(&mut connection, PollFlags::IN, &[None; CONNECTION_COUNT])
            .unwrap(),
        ConnectionAction::Close,
    );
    fixture.server.close_connection(&mut connection).unwrap();

    let (mut connection, mut peer) = connected_pair();
    connection
        .request
        .as_mut()
        .unwrap()
        .respond(&mut connection.buffer, response::INVALID_REQUEST)
        .unwrap();
    assert_eq!(
        fixture
            .server
            .step_connection(
                &mut connection,
                PollFlags::empty(),
                &[None; CONNECTION_COUNT]
            )
            .unwrap(),
        ConnectionAction::KeepOpen,
    );

    // Sending the last bytes leaves the connection open. The next turn notices it is done.
    assert_eq!(
        fixture
            .server
            .step_connection(&mut connection, PollFlags::OUT, &[None; CONNECTION_COUNT])
            .unwrap(),
        ConnectionAction::KeepOpen,
    );
    let mut has_closed = false;
    for _ in 0..16 {
        if fixture
            .server
            .step_connection(&mut connection, PollFlags::OUT, &[None; CONNECTION_COUNT])
            .unwrap()
            == ConnectionAction::Close
        {
            fixture.server.close_connection(&mut connection).unwrap();
            has_closed = true;
            break;
        }
    }
    assert!(
        has_closed,
        "a small buffered response must finish within the turn budget"
    );
    let mut received = Vec::new();
    peer.read_to_end(&mut received).unwrap();
    assert_eq!(received, b"HTTP/1.1 400 Result\r\nContent-Length: 16\r\nContent-Type: text/plain\r\nConnection: close\r\n\r\ninvalid request\n");
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_enumeration_errors_never_claim_empty_or_finish_recovery() {
    let directory = OwnedDirectory::new();
    {
        let _fault = faults::install(Faults {
            enumeration_calls_before_failure: Some(0),
            ..Faults::default()
        });
        assert!(matches!(Files::open(&directory.0), Err(files::Error::Io)));
        assert_eq!(fs::read_dir(&directory.0).unwrap().count(), 0);
    }

    let storage = Files::open(&directory.0).unwrap();

    // Independent KUNA0001 bytes for "abc", including its literal SHA-256 digest.
    let mut retained = b"KUNA0001".to_vec();
    retained.extend_from_slice(&3_u64.to_le_bytes());
    retained.extend_from_slice(&[
        0xba, 0x78, 0x16, 0xbf, 0x8f, 0x01, 0xcf, 0xea, 0x41, 0x41, 0x40, 0xde, 0x5d, 0xae, 0x22,
        0x23, 0xb0, 0x03, 0x61, 0xa3, 0x96, 0x17, 0x7a, 0x9c, 0xb4, 0x10, 0xff, 0x61, 0xf2, 0x00,
        0x15, 0xad,
    ]);
    retained.extend_from_slice(b"abc");
    let path = directory.0.join("a".repeat(64));
    fs::write(&path, &retained).unwrap();
    let mut state = Engine::new(Config::standard(1024), Limits::default()).unwrap();
    {
        let _fault = faults::install(Faults {
            enumeration_calls_before_failure: Some(1),
            ..Faults::default()
        });
        assert!(matches!(storage.recover(&mut state), Err(files::Error::Io)));
        assert!(directory.0.join(".kuna").is_file());
    }

    // Recovery starts with fresh metadata after failure, but keeps the same owned store.
    assert_eq!(fs::read(&path).unwrap(), retained);
    let mut restarted = Engine::new(Config::standard(1024), Limits::default()).unwrap();
    storage.recover(&mut restarted).unwrap();
    assert_eq!(restarted.inspect(0).stored_bytes, 51);
    assert!(restarted.lookup(key()).is_some());
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_creation_failure_keeps_charge_until_cleanup_and_allows_retry() {
    let mut fixture = Fixture::new(148);
    let (mut connection, _peer) = connected_pair();

    // Block the first entry's private name before creation, even when tests run as root.
    // The literal name makes a lost fault schedule fail at the response assertion below.
    let blocker = fixture.directory.0.join(".upload-0-1");
    fs::create_dir(&blocker).unwrap();
    fixture
        .server
        .begin_upload(
            connection.request.as_mut().unwrap(),
            &mut connection.buffer,
            key(),
            100,
            b"",
        )
        .unwrap();

    let Phase::Response(response) = &connection.request.as_ref().unwrap().phase else {
        panic!("creation failure must produce an HTTP response");
    };
    assert_eq!(
        &connection.buffer[..response.output.used_bytes],
        b"HTTP/1.1 507 Result\r\nContent-Length: 21\r\nContent-Type: text/plain\r\nConnection: close\r\n\r\nfile creation failed\n"
    );
    assert!(matches!(&response.retained, Owner::None));
    assert_eq!(fixture.server.io_failure_count, 1);
    assert_eq!(fixture.server.last_io_failure, Some("Io"));
    assert!(fixture.server.engine.lookup(key()).is_none());
    let failed = fixture.server.engine.inspect(0);
    // A 100-byte reservation plus the independently specified 48-byte envelope remains charged.
    assert_eq!((failed.reserved_bytes, failed.stored_bytes), (0, 148));
    assert!(blocker.is_dir());
    assert_eq!(fs::read_dir(&fixture.directory.0).unwrap().count(), 2);

    fixture.server.close_connection(&mut connection).unwrap();
    fixture.server.cleanup_step().unwrap();
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 148);
    assert_eq!(fixture.server.io_failure_count, 2);
    assert!(blocker.is_dir());

    fs::remove_dir(&blocker).unwrap();
    fixture.server.cleanup_step().unwrap();
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 0);
    assert_eq!(fs::read_dir(&fixture.directory.0).unwrap().count(), 1);

    fixture.put(b"new");
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 51);
    assert_eq!(
        &fs::read(fixture.directory.0.join("a".repeat(64))).unwrap()[48..],
        b"new"
    );
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_initial_envelope_failure_keeps_file_and_charge_until_cleanup() {
    for prefix_bytes in [0, 7] {
        let mut fixture = Fixture::new(148);
        let (mut connection, _peer) = connected_pair();
        let request_prefix_pointer = connection.request_prefix.as_ptr();
        let transfer_buffer_pointer = connection.buffer.as_ptr();
        let _fault = faults::install(Faults {
            initial_envelope_prefix_bytes: Some(prefix_bytes),
            ..Faults::default()
        });

        let result = fixture.server.begin_upload(
            connection.request.as_mut().unwrap(),
            &mut connection.buffer,
            key(),
            100,
            b"",
        );
        assert!(matches!(result, Err(Error::Io)));
        let private: Vec<_> = fs::read_dir(&fixture.directory.0)
            .unwrap()
            .map(|record| record.unwrap().path())
            .filter(|path| {
                path.file_name()
                    .unwrap()
                    .to_str()
                    .unwrap()
                    .starts_with(".upload-")
            })
            .collect();
        assert_eq!(private.len(), 1);
        assert_eq!(
            fs::metadata(&private[0]).unwrap().len(),
            prefix_bytes as u64
        );
        assert!(matches!(
            connection.request.as_ref().unwrap().phase,
            Phase::Headers { .. }
        ));
        let applied = fixture.server.engine.inspect(0);
        assert_eq!((applied.reserved_bytes, applied.stored_bytes), (0, 148));

        fixture.server.close_connection(&mut connection).unwrap();
        let cancelled = fixture.server.engine.inspect(0);
        assert_eq!((cancelled.reserved_bytes, cancelled.stored_bytes), (0, 148));
        assert!(private[0].exists());
        assert_eq!(connection.request_prefix.as_ptr(), request_prefix_pointer);
        assert_eq!(connection.buffer.as_ptr(), transfer_buffer_pointer);

        fixture.server.cleanup_step().unwrap();
        assert!(!private[0].exists());
        assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 0);
        fixture.put(b"new");
        assert_eq!(
            fs::read(fixture.directory.0.join("a".repeat(64))).unwrap()[48..],
            *b"new"
        );
    }
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_private_body_partial_error_applies_progress_before_cancel_and_cleanup() {
    for prefix_bytes in [0, 3] {
        let mut fixture = Fixture::new(1024);
        let (mut connection, _peer) = connected_pair();
        {
            let _fault = faults::install(Faults {
                private_write_bytes_before_failure: Some(prefix_bytes),
                ..Faults::default()
            });
            let result = fixture.server.begin_upload(
                connection.request.as_mut().unwrap(),
                &mut connection.buffer,
                key(),
                8,
                b"abcdefgh",
            );
            assert!(matches!(result, Err(Error::Io)));
            let Phase::Upload(upload) = &connection.request.as_ref().unwrap().phase else {
                panic!("the request must own its returned descriptor after write failure");
            };
            assert_eq!(upload.written_bytes, prefix_bytes as u64);
            assert_eq!(
                fixture
                    .server
                    .engine
                    .upload(upload.id)
                    .unwrap()
                    .written_bytes(),
                prefix_bytes as u64
            );
            assert_eq!(
                upload.file.file().metadata().unwrap().len(),
                48 + prefix_bytes as u64
            );
            let private = fixture.directory.0.join(format!(
                ".upload-{}-{}",
                upload.entry.slot(),
                upload.entry.generation()
            ));
            assert_eq!(
                &fs::read(private).unwrap()[48..],
                &b"abcdefgh"[..prefix_bytes]
            );
            assert_eq!(fixture.server.engine.inspect(0).reserved_bytes, 56);
            assert_eq!(fixture.server.engine.operations().available, 8);
            fixture.server.close_connection(&mut connection).unwrap();
            assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 56);
        }
        fixture.server.cleanup_step().unwrap();
        assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 0);
        fixture.put(b"healthy");
        assert_eq!(
            &fs::read(fixture.directory.0.join("a".repeat(64))).unwrap()[48..],
            b"healthy"
        );
    }
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_cancelled_owned_write_settles_before_cleanup_after_slot_reuse() {
    let mut fixture = Fixture::new(4096);
    let old = fixture.server.engine.begin_upload(key(), 4).unwrap();
    let entry = fixture.server.engine.upload(old).unwrap().entry();
    let mut file = fixture.server.storage.create(entry).unwrap();
    files::write_initial_envelope(&mut file).unwrap();
    let job = fixture
        .server
        .engine
        .prepare_write(old, PrivateFile::new(file), b"body")
        .unwrap();
    let mut queued = None;
    let operation = fixture
        .server
        .engine
        .submit(job, |job| {
            queued = Some(job);
            Submission::Accepted
        })
        .unwrap();
    fixture.server.engine.executing(operation).unwrap();
    fixture.server.engine.cancel_upload(old).unwrap();
    let replacement = fixture.server.engine.begin_upload(Key::Probe, 4).unwrap();
    assert_eq!(old.slot(), replacement.slot());
    assert_ne!(old.generation(), replacement.generation());
    let path = fixture
        .directory
        .0
        .join(format!(".upload-{}-{}", entry.slot(), entry.generation()));
    fixture.server.cleanup_step().unwrap();
    assert!(path.is_file());
    assert_eq!(
        fixture
            .server
            .engine
            .prepare_cleanup::<std::fs::File>(entry)
            .err(),
        Some(kuna_engine::OperationError::State)
    );
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 52);

    let completion = queued.unwrap().execute(files::write_private);
    let receipt = completion.receipt();
    assert!(fixture.server.engine.finished(receipt).unwrap());
    fixture.server.cleanup_step().unwrap();
    assert!(path.is_file());
    assert_eq!(fixture.server.engine.operations().awaiting_application, 1);
    let AppliedWrite { private: file, outcome, delivered } =
        fixture.server.engine.apply(completion).unwrap();
    assert!(!delivered);
    assert_eq!(outcome.written_bytes(), 4);
    assert_eq!(outcome.failure(), None);
    assert_eq!(&fs::read(&path).unwrap()[48..], b"body");
    assert_eq!(
        fixture
            .server
            .engine
            .upload(replacement)
            .unwrap()
            .written_bytes(),
        0
    );
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 52);
    assert!(!fixture.server.engine.finished(receipt).unwrap());
    drop(file);
    fixture.server.cleanup_step().unwrap();
    assert!(!path.exists());
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 0);
    assert_eq!(fixture.server.engine.inspect(0).reserved_bytes, 52);
    assert_eq!(fixture.server.engine.operations().available, 8);
    fixture.server.engine.cancel_upload(replacement).unwrap();
    fixture.server.cleanup_step().unwrap();
    fixture.put(b"healthy");
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_owned_setup_and_unlink_retain_descriptors_and_charges_until_application() {
    let mut fixture = Fixture::new(4096);
    let upload = fixture.server.engine.begin_upload(key(), 8).unwrap();
    let entry = fixture.server.engine.upload(upload).unwrap().entry();
    let job = fixture
        .server
        .engine
        .prepare_setup::<std::fs::File>(upload)
        .unwrap();
    let mut queued = None;
    let id = fixture
        .server
        .engine
        .submit(job, |job| {
            queued = Some(job);
            Submission::Accepted
        })
        .unwrap();
    fixture.server.engine.executing(id).unwrap();
    let _fault = faults::install(Faults {
        initial_envelope_prefix_bytes: Some(7),
        ..Faults::default()
    });
    let completion = queued.unwrap().setup(|entry| {
        let mut file = PrivateFile::new(fixture.server.storage.create(entry).unwrap());
        let success = files::write_initial_envelope(file.file_mut()).is_ok();
        SetupResult { private: Some(file), succeeded: success }
    });
    let path = fixture
        .directory
        .0
        .join(format!(".upload-{}-{}", entry.slot(), entry.generation()));
    assert_eq!(fs::metadata(&path).unwrap().len(), 7);
    fixture.server.engine.cancel_upload(upload).unwrap();
    let replacement = fixture.server.engine.begin_upload(Key::Probe, 4).unwrap();
    assert_eq!(replacement.slot(), upload.slot());
    fixture.server.cleanup_step().unwrap();
    assert!(path.exists());
    assert!(
        fixture
            .server
            .engine
            .finished(completion.receipt())
            .unwrap()
    );
    assert_eq!(fixture.server.engine.operations().awaiting_application, 1);
    let AppliedLifecycle {
        private: file,
        succeeded: success,
        delivered,
    } = fixture.server.engine.apply_lifecycle(completion).unwrap();
    assert!(!success && !delivered);
    let file = file.unwrap();
    let held = file.file().metadata().unwrap();
    let named = fs::metadata(&path).unwrap();
    assert_eq!((held.dev(), held.ino()), (named.dev(), named.ino()));
    assert_eq!(held.len(), 7);
    drop(file);
    let job = fixture
        .server
        .engine
        .prepare_cleanup::<std::fs::File>(entry)
        .unwrap();
    let mut queued = None;
    let id = fixture
        .server
        .engine
        .submit(job, |job| {
            queued = Some(job);
            Submission::Accepted
        })
        .unwrap();
    fixture.server.engine.executing(id).unwrap();
    let completion = queued
        .unwrap()
        .cleanup(|entry| fixture.server.storage.remove_private(entry).is_ok());
    assert!(!path.exists());
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 56);
    assert!(
        fixture
            .server
            .engine
            .finished(completion.receipt())
            .unwrap()
    );
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 56);
    fixture.server.engine.apply_lifecycle(completion).unwrap();
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 0);
    fixture.server.engine.cancel_upload(replacement).unwrap();
    fixture.server.cleanup_step().unwrap();
    fixture.put(b"healthy");
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_rename_completion_holds_namespace_fence_and_old_reader_until_application() {
    let mut fixture = Fixture::new(4096);
    let old = fixture.put(b"old");
    let reader = fixture.open_read();
    let old_file = reader.file().unwrap();
    let upload = fixture.server.engine.begin_upload(key(), 4).unwrap();
    let setup = fixture.server.engine.prepare_setup(upload).unwrap();
    let completion = fixture
        .server
        .execute_job(setup, |job, storage| {
            job.setup(|entry| {
                let mut file = PrivateFile::new(storage.create(entry).unwrap());
                let success = files::write_initial_envelope(file.file_mut()).is_ok();
                SetupResult { private: Some(file), succeeded: success }
            })
        })
        .unwrap();
    let applied = fixture.server.engine.apply_lifecycle(completion).unwrap();
    assert!(applied.succeeded);
    let job = fixture
        .server
        .engine
        .prepare_write(upload, applied.private.unwrap(), b"next")
        .unwrap();
    let mut queued = None;
    let id = fixture
        .server
        .engine
        .submit(job, |job| {
            queued = Some(job);
            Submission::Accepted
        })
        .unwrap();
    fixture.server.engine.executing(id).unwrap();
    let completion = queued.unwrap().execute(files::write_private);
    fixture
        .server
        .engine
        .finished(completion.receipt())
        .unwrap();
    let AppliedWrite { private: file, .. } = fixture.server.engine.apply(completion).unwrap();
    let job = fixture
        .server
        .engine
        .prepare_publication(upload, file)
        .unwrap();
    let mut queued = None;
    let id = fixture
        .server
        .engine
        .submit(job, |job| {
            queued = Some(job);
            Submission::Accepted
        })
        .unwrap();
    fixture.server.engine.executing(id).unwrap();
    let completion = queued
        .unwrap()
        .publish(|file, entry, value| fixture.server.storage.publish(file, entry, value).is_ok());
    let path = fixture.directory.0.join("a".repeat(64));
    assert_eq!(&fs::read(&path).unwrap()[48..], b"next");
    assert_ne!(
        old_file.metadata().unwrap().ino(),
        fs::metadata(&path).unwrap().ino()
    );
    let mut bytes = [0; 3];
    old_file.read_exact_at(&mut bytes, 48).unwrap();
    assert_eq!(&bytes, b"old");
    for _ in 0..2 {
        assert_eq!(
            fixture.server.engine.prepare_read::<fs::File>(key()).err(),
            Some(OperationError::Core(Failure::Busy))
        );
        assert_eq!(
            fixture.server.engine.prepare_eviction(4).err(),
            Some(OperationError::Core(Failure::Busy))
        );
        assert_eq!(fixture.server.engine.lookup(key()), Some(old));
        assert_eq!(fixture.server.engine.inspect(0).reserved_bytes, 52);
        fixture
            .server
            .engine
            .finished(completion.receipt())
            .unwrap();
    }
    let AppliedLifecycle { private: file, succeeded: success, .. } =
        fixture.server.engine.apply_lifecycle(completion).unwrap();
    assert!(success);
    drop(file);
    assert_eq!(
        fixture.server.engine.entry(old).unwrap().state(),
        EntryState::Retired
    );
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 103);
    let new_reader = fixture.open_read();
    assert_ne!(
        fixture
            .server
            .engine
            .reader(new_reader.reader())
            .unwrap()
            .entry(),
        old
    );
    fixture.server.engine.close_read(new_reader).unwrap();
    fixture.server.engine.close_read(reader).unwrap();
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 52);
    fixture.put(b"healthy");
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_failed_private_unlink_retains_charge_and_blocks_admission_until_retry() {
    let mut fixture = Fixture::new(148);
    let (mut connection, _peer) = connected_pair();
    fixture
        .server
        .begin_upload(
            connection.request.as_mut().unwrap(),
            &mut connection.buffer,
            key(),
            100,
            b"part",
        )
        .unwrap();
    fixture.server.close_connection(&mut connection).unwrap();

    {
        let _fault = faults::install(Faults {
            should_fail_private_unlink: true,
            ..Faults::default()
        });
        fixture.server.cleanup_step().unwrap();
        let cancelled = fixture.server.engine.inspect(0);
        assert_eq!((cancelled.reserved_bytes, cancelled.stored_bytes), (0, 148));
        assert_eq!(fixture.server.io_failure_count, 1);
        assert_eq!(fixture.server.last_io_failure, Some("Io"));
        assert_eq!(fs::read_dir(&fixture.directory.0).unwrap().count(), 2);

        let (mut rejected, _peer) = connected_pair();
        fixture
            .server
            .begin_upload(
                rejected.request.as_mut().unwrap(),
                &mut rejected.buffer,
                key(),
                1,
                b"x",
            )
            .unwrap();
        assert!(rejected.buffer.starts_with(b"HTTP/1.1 507 "));
        assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 148);
        fixture.server.close_connection(&mut rejected).unwrap();
    }

    fixture.server.cleanup_step().unwrap();
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 0);
    assert_eq!(fs::read_dir(&fixture.directory.0).unwrap().count(), 1);
    fixture.put(b"new");
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 51);
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_error_responses_retain_reader_ownership_through_replacement_and_close() {
    #[derive(Debug)]
    enum Damage {
        Missing,
        Envelope,
        LengthOverflow,
        Metadata,
        Body,
    }

    for damage in
        [Damage::Missing, Damage::Envelope, Damage::LengthOverflow, Damage::Metadata, Damage::Body]
    {
        let mut fixture = Fixture::new(4096);
        let old = fixture.put(b"old");
        let path = fixture.directory.0.join("a".repeat(64));
        match damage {
            Damage::Missing => fs::remove_file(&path).unwrap(),
            Damage::Envelope => fs::write(&path, b"broken").unwrap(),
            Damage::LengthOverflow | Damage::Metadata | Damage::Body => {
                let mut bytes = fs::read(&path).unwrap();
                match damage {
                    Damage::LengthOverflow => bytes[8..16].copy_from_slice(&u64::MAX.to_le_bytes()),
                    Damage::Metadata => bytes[16] ^= 1,
                    Damage::Body => bytes[48..].copy_from_slice(b"bad"),
                    Damage::Missing | Damage::Envelope => unreachable!(),
                }
                fs::write(&path, bytes).unwrap();
            }
        }

        let original = match damage {
            Damage::Missing => None,
            _ => Some((fs::metadata(&path).unwrap(), fs::read(&path).unwrap())),
        };
        let (mut connection, _peer) = connected_pair();
        fixture
            .server
            .begin_read(
                connection.request.as_mut().unwrap(),
                &mut connection.buffer,
                key(),
            )
            .unwrap();
        if matches!(connection.request.as_ref().unwrap().phase, Phase::Verify(_)) {
            fixture
                .server
                .step_connection(
                    &mut connection,
                    PollFlags::empty(),
                    &[None; CONNECTION_COUNT],
                )
                .unwrap();
        }
        assert!(
            connection.buffer.starts_with(b"HTTP/1.1 500 "),
            "{damage:?}"
        );
        let view = connection.view(0).unwrap();
        assert_eq!(view.phase, ConnectionPhase::Response);
        assert!(view.reader.is_some());
        assert_eq!(fixture.server.engine.entry(old).unwrap().reader_count(), 1);

        // Failed encoding must keep the previous response's pin until normal connection cleanup.
        let result = connection
            .request
            .as_mut()
            .unwrap()
            .respond(&mut [0; 1], response::READ_FAILED);
        assert!(matches!(result, Err(Error::ResponseTooLarge)));
        assert_eq!(connection.view(0).unwrap().reader, view.reader);

        fixture.put(b"newer");
        let Phase::Response(response) = &connection.request.as_ref().unwrap().phase else {
            panic!("the error response must still own the old reader");
        };
        match (&damage, &response.retained) {
            (Damage::Missing, Owner::Read(read)) => assert!(read.file().is_none()),
            (_, Owner::Read(read)) => {
                let (metadata, bytes) = original.as_ref().unwrap();
                let held = read.file().unwrap().metadata().unwrap();
                assert_eq!((held.dev(), held.ino()), (metadata.dev(), metadata.ino()));
                assert_ne!(held.ino(), fs::metadata(&path).unwrap().ino());
                let mut observed = [0; 64];
                read.file()
                    .unwrap()
                    .read_exact_at(&mut observed[..bytes.len()], 0)
                    .unwrap();
                assert_eq!(&observed[..bytes.len()], bytes);
            }
            _ => panic!("the response lost its descriptor or pin: {damage:?}"),
        }
        assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 104);
        assert_eq!(
            fixture.server.engine.entry(old).unwrap().state(),
            EntryState::Retired
        );
        fixture.server.close_connection(&mut connection).unwrap();
        assert!(fixture.server.engine.entry(old).is_none());
        assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 53);
        assert_eq!(fs::read(path).unwrap()[48..], *b"newer");
    }
}
