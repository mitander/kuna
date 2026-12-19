//! Unrelated-key progress while real open, rename and unlink results remain unapplied.

use kuna_engine::{OpenResult, inspection::NamespaceOwner};

use super::*;

/// Publishes `Key::Probe`, reads it with verification, then evicts it without displacing `held`.
/// Start with `held` as the fixture's only namespace owner and `Key::Probe` unused. Successive
/// calls can reuse the probe's entry and operation slots while `held` remains in place.
pub(super) fn progress_other_key(fixture: &mut Fixture, held: NamespaceOwner) {
    assert_owners(fixture, &[held]);
    let before = fixture.server.engine.inspect(0);
    let (upload, private) = fixture.written_upload_for(Key::Probe, b"bravo");
    let entry = fixture.server.engine.upload(upload).unwrap().entry();
    let path = fixture.directory.0.join("probe");
    let job = fixture
        .server
        .engine
        .prepare_publication(upload, private)
        .unwrap();
    let owner = NamespaceOwner::Publication(job.id());
    let job = issue_job(&mut fixture.server.engine, job);
    let completion = job.publish(|file, entry, value| {
        fixture
            .server
            .storage
            .try_publish(file, entry, value)
            .unwrap()
    });
    assert_eq!(&fs::read(&path).unwrap()[48..], b"bravo");
    assert_owners(fixture, &[held, owner]);
    assert_eq!(fixture.server.engine.lookup(Key::Probe), None);
    assert_eq!(
        fixture.server.engine.inspect(0).reserved_bytes,
        before.reserved_bytes + 53
    );
    fixture
        .server
        .engine
        .finished(completion.receipt())
        .unwrap();
    drop(
        fixture
            .server
            .engine
            .apply_publication(completion)
            .unwrap()
            .private,
    );
    assert_eq!(fixture.server.engine.lookup(Key::Probe), Some(entry));
    assert_eq!(
        fixture.server.engine.inspect(0).stored_bytes,
        before.stored_bytes + 53
    );

    let job = fixture
        .server
        .engine
        .prepare_read(Key::Probe)
        .unwrap()
        .unwrap();
    let job = issue_job(&mut fixture.server.engine, job);
    let completion = job.open(|value| fixture.server.storage.open_value(value));
    fixture
        .server
        .engine
        .finished(completion.receipt())
        .unwrap();
    let read = fixture
        .server
        .engine
        .apply_read(completion, &mut [])
        .unwrap()
        .read;
    let descriptor = DescriptorObservation::new(read.file().unwrap(), &path);
    let named = fs::metadata(&path).unwrap();
    let opened = read.file().unwrap().metadata().unwrap();
    assert_eq!((opened.dev(), opened.ino()), (named.dev(), named.ino()));
    assert_eq!(
        fixture.server.engine.reader(read.reader()).unwrap().entry(),
        entry
    );
    assert_eq!(
        fixture.server.engine.entry(entry).unwrap().reader_count(),
        1
    );

    let job = fixture.server.engine.prepare_verification(read).unwrap();
    let completion = fixture
        .execute_job(job, |job, _| {
            job.read(|file, bytes, offset| files::read_at(file, bytes, offset))
        })
        .unwrap();
    let applied = fixture
        .server
        .engine
        .apply_read(completion, &mut [])
        .unwrap();
    assert_eq!(applied.outcome.failure(), None);
    let read = applied.read;
    assert!(read.is_verified());

    let job = fixture.server.engine.prepare_stream(read).unwrap();
    let completion = fixture
        .execute_job(job, |job, _| {
            job.read(|file, bytes, offset| files::read_at(file, bytes, offset))
        })
        .unwrap();
    let mut bytes = [0; 5];
    let applied = fixture
        .server
        .engine
        .apply_read(completion, &mut bytes)
        .unwrap();
    assert_eq!(&bytes, b"bravo");
    assert_eq!(applied.outcome.failure(), None);

    fixture.finish_read(applied.read);
    descriptor.assert_closed();
    assert_eq!(
        fixture.server.engine.entry(entry).unwrap().reader_count(),
        0
    );

    let job = fixture.server.engine.prepare_eviction(4).unwrap().unwrap();
    let owner = NamespaceOwner::Eviction(job.id());
    let job = issue_job(&mut fixture.server.engine, job);
    let completion = job.evict(|key| {
        assert_eq!(key, Key::Probe);
        fixture.server.storage.evict(key).is_ok()
    });
    assert!(!path.exists());
    assert_owners(fixture, &[held, owner]);
    assert_eq!(
        fixture.server.engine.inspect(0).stored_bytes,
        before.stored_bytes + 53
    );
    fixture
        .server
        .engine
        .finished(completion.receipt())
        .unwrap();
    assert!(fixture.server.engine.apply_eviction(completion).unwrap());
    assert!(fixture.server.engine.entry(entry).is_none());
    let after = fixture.server.engine.inspect(0);
    assert_eq!(
        (after.reserved_bytes, after.stored_bytes),
        (before.reserved_bytes, before.stored_bytes)
    );
    assert_owners(fixture, &[held]);
}

fn assert_owners(fixture: &Fixture, expected: &[NamespaceOwner]) {
    let capture = fixture.server.engine.operations();
    assert_eq!(
        capture.namespace_owners.iter().flatten().count(),
        expected.len()
    );
    for owner in expected {
        assert!(capture.namespace_owners.contains(&Some(*owner)));
    }
    assert_eq!(capture.available, 8 - expected.len());
    assert_eq!(capture.buffers_available, 8);
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_cancelled_open_orders_same_key_publication_without_blocking_other_keys() {
    let mut fixture = Fixture::new(4096);
    let old = fixture.put(b"old");
    let (upload, private) = fixture.written_upload(b"next");
    let job = fixture.server.engine.prepare_read(key()).unwrap().unwrap();
    let reader = job.reader();
    let owner = NamespaceOwner::ReadOpen(job.id());
    let job = issue_job(&mut fixture.server.engine, job);
    let path = fixture.directory.0.join("a".repeat(64));
    let mut descriptor = None;
    let completion = job.open(|value| {
        let result = fixture.server.storage.open_value(value);
        if let OpenResult::Opened(file) = &result {
            let mut bytes = [0; 3];
            file.read_exact_at(&mut bytes, 48).unwrap();
            assert_eq!(&bytes, b"old");
            descriptor = Some(DescriptorObservation::new(file, &path));
        } else {
            panic!("fixture value must open");
        }
        result
    });
    let descriptor = descriptor.unwrap();
    let (error, private) = fixture
        .server
        .engine
        .prepare_publication(upload, private)
        .err()
        .unwrap()
        .into_parts();
    assert_eq!(error, OperationError::Core(Failure::Busy));
    fixture.assert_namespace_fenced();
    progress_other_key(&mut fixture, owner);
    descriptor.assert_open();
    assert_eq!(fixture.server.engine.entry(old).unwrap().reader_count(), 1);

    fixture.server.engine.cancel_read(reader).unwrap();
    fixture
        .server
        .engine
        .finished(completion.receipt())
        .unwrap();
    progress_other_key(&mut fixture, owner);
    descriptor.assert_open();
    fixture.assert_charges(52, 51);
    let read = fixture
        .server
        .engine
        .apply_read(completion, &mut [])
        .unwrap()
        .read;
    descriptor.assert_open();
    assert_eq!(fixture.server.engine.entry(old).unwrap().reader_count(), 1);
    fixture.finish_read(read);
    descriptor.assert_closed();
    assert_eq!(fixture.server.engine.entry(old).unwrap().reader_count(), 0);
    let job = fixture
        .server
        .engine
        .prepare_publication(upload, private)
        .unwrap();
    let completion = fixture
        .execute_job(job, |job, storage| {
            job.publish(|file, entry, value| storage.try_publish(file, entry, value).unwrap())
        })
        .unwrap();
    assert!(
        fixture
            .server
            .engine
            .apply_publication(completion)
            .unwrap()
            .succeeded
    );
    let read = fixture.open_read();
    let mut bytes = [0; 4];
    read.file().unwrap().read_exact_at(&mut bytes, 48).unwrap();
    assert_eq!(&bytes, b"next");
    fixture.finish_read(read);
    assert!(fixture.server.engine.entry(old).is_none());
    fixture.assert_charges(0, 52);
    assert_owners(&fixture, &[]);
}
