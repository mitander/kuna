//! Exercise the executor with real worker threads. Tests control when workers run and check which
//! results reach the driver, including when a wake fails. Each test owns its store, descriptors,
//! wake sockets and workers.

use std::{
    fs,
    path::PathBuf,
    time::{Duration, Instant},
};

use kuna_core::{Config, EntryId, EntryState, Failure, Key, UploadId};
use kuna_engine::{
    Closing, Job, Limits, OperationError, PinnedRead, PrivateFile, SetupJob, Submission,
};
use rustix::event::{PollFd, PollFlags, Timespec, poll};

use super::{work::DiskCompletion, *};
use crate::test_directory::TestDirectory;

const WAIT_MAX: Duration = Duration::from_secs(5);

struct Store {
    files: Arc<Files>,
    directory: TestDirectory,
}

impl Store {
    fn new() -> Self {
        let directory = TestDirectory::new();
        let files = Arc::new(Files::open(&directory.0).unwrap());
        Self { files, directory }
    }

    fn files(&self) -> Arc<Files> {
        Arc::clone(&self.files)
    }

    fn start(&self, workers_max: usize, controls: Controls) -> (Engine, Executor) {
        let engine = engine(2);
        let executor =
            Executor::start_controlled(&engine, self.files(), settings(workers_max), controls)
                .unwrap();
        (engine, executor)
    }

    fn probe(&self) -> PathBuf {
        self.directory.0.join("probe")
    }

    fn private(&self, entry: EntryId) -> PathBuf {
        self.directory
            .0
            .join(format!(".upload-{}-{}", entry.slot(), entry.generation()))
    }
}

struct Gate {
    entered: Receiver<()>,
    release: SyncSender<()>,
    hook: Arc<dyn Fn() + Send + Sync>,
}

impl Gate {
    fn new() -> Self {
        let (entered, received) = mpsc::sync_channel(1);
        let (release, allowed) = mpsc::sync_channel(1);
        let allowed = Mutex::new(allowed);
        let used = AtomicBool::new(false);
        let hook = Arc::new(move || {
            if !used.swap(true, Ordering::AcqRel) {
                entered.send(()).unwrap();
                #[expect(
                    clippy::let_underscore_must_use,
                    reason = "A message or sender disconnection opens the gate, including during assertion unwinding"
                )]
                let _ = allowed.lock().unwrap().recv();
            }
        });
        Self { entered: received, release, hook }
    }

    fn after_started(&self) -> Arc<dyn Fn(OperationId) + Send + Sync> {
        let hook = Arc::clone(&self.hook);
        Arc::new(move |_| hook())
    }

    fn wait(&self) {
        self.entered.recv_timeout(WAIT_MAX).unwrap();
    }

    fn open(&self) {
        self.release.send(()).unwrap();
    }
}

fn engine(operations_max: usize) -> Engine {
    Engine::new(
        Config {
            disk_bytes_max: 4096,
            entries_max: 8,
            uploads_max: 3,
            readers_max: 3,
        },
        Limits {
            operations_max,
            buffers_max: operations_max,
        },
    )
    .unwrap()
}

fn settings(workers_max: usize) -> Settings {
    Settings { workers_max, ..Settings::default() }
}

// These tests inspect reservations and take join handles directly from the native endpoint.
// Keep the offered setup job on rejection, including when both offers are checked after exit.
fn offer_setup(executor: &mut Executor, job: SetupJob<fs::File>) -> Submission<SetupJob<fs::File>> {
    match executor.try_submit(DiskJob::Setup(job)) {
        Ok(()) => Submission::Accepted,
        Err(DiskJob::Setup(job)) => Submission::Rejected(job),
        Err(_) => panic!("returned a different job kind"),
    }
}

fn submit<P>(
    executor: &mut Executor,
    engine: &mut Engine,
    job: Job<P>,
    wrap: impl FnOnce(Job<P>) -> DiskJob,
) -> OperationId {
    engine
        .submit(job, |job| {
            if let Err(rejected) = executor.try_submit(wrap(job)) {
                panic!("unexpected rejection of {:?}", rejected.id());
            }
            Submission::Accepted
        })
        .unwrap()
}

fn other_key() -> Key {
    Key::object(&[b'a'; 64]).unwrap()
}

fn rejected_setup(
    executor: &mut Executor,
    engine: &mut Engine,
    upload: UploadId,
) -> SetupJob<fs::File> {
    let job = engine.prepare_setup(upload).unwrap();
    let id = job.id();
    let (error, job) = engine
        .submit(job, |job| offer_setup(executor, job))
        .unwrap_err()
        .into_parts();
    assert_eq!(error, OperationError::Submission);
    assert_eq!(job.id(), id);
    job
}

fn submit_setup(executor: &mut Executor, engine: &mut Engine, key: Key) -> (OperationId, EntryId) {
    let upload = engine.begin_upload(key, 0).unwrap();
    let entry = engine.upload(upload).unwrap().entry();
    let job = engine.prepare_setup(upload).unwrap();
    let id = submit(executor, engine, job, DiskJob::Setup);
    (id, entry)
}

fn next(executor: &mut Executor) -> Event {
    let deadline = Instant::now() + WAIT_MAX;
    loop {
        if let Some(event) = executor.try_next().unwrap() {
            return event;
        }
        assert!(Instant::now() < deadline, "worker event did not arrive");
        let wake_fd = executor.wakeup_fd();
        let mut fds = [PollFd::new(&wake_fd, PollFlags::IN)];
        poll(&mut fds, Some(&Timespec { tv_sec: 0, tv_nsec: 10_000_000 })).unwrap();
        executor.drain_wakeup().unwrap();
    }
}

/// Routes Started events and records the next receipt, leaving its result unapplied.
fn record_next_completion(executor: &mut Executor, engine: &mut Engine) -> Returned {
    loop {
        match next(executor) {
            Event::Started(id) => engine.executing(id).unwrap(),
            Event::Completed(returned) => {
                assert!(engine.finished(returned.receipt()).unwrap());
                assert!(!engine.finished(returned.receipt()).unwrap());
                return returned;
            }
            Event::Unknown(_) => panic!("a healthy schedule lost an outcome"),
        }
    }
}

fn check_unknown(executor: &mut Executor, engine: &mut Engine, id: OperationId) {
    assert!(matches!(next(executor), Event::Started(started) if started == id));
    engine.executing(id).unwrap();
    assert!(matches!(next(executor), Event::Unknown(unknown) if unknown == id));
}

fn wait_for_worker_exit(executor: &Executor) {
    let deadline = Instant::now() + WAIT_MAX;
    while !executor.workers[0].is_finished() {
        assert!(Instant::now() < deadline, "worker did not exit");
        thread::yield_now();
    }
}

fn break_wake(executor: &Executor) {
    // Read-side shutdown alone did not make peer writes fail on macOS.
    executor
        .wake
        .writer
        .shutdown(std::net::Shutdown::Write)
        .unwrap();
}

fn check_exit_wake(executor: &Executor) {
    let mut bytes = [0; 2];
    assert_eq!((&executor.wake_reader).read(&mut bytes).unwrap(), 1);
    assert_eq!(bytes[0], 1);
}

fn stop_undrained(executor: &mut Executor) -> Vec<JoinHandle<()>> {
    executor.stop();
    assert_eq!(executor.join_if_drained(), Ok(false));
    std::mem::take(&mut executor.workers)
}

fn finish(executor: &mut Executor, expected: Result<bool, Error>) {
    executor.stop();
    let deadline = Instant::now() + WAIT_MAX;
    loop {
        let result = executor.join_if_drained();
        if result != Ok(false) {
            assert_eq!(result, expected);
            return;
        }
        assert!(Instant::now() < deadline, "workers did not retire");
        thread::yield_now();
    }
}

fn check_charges(engine: &Engine, reserved_bytes: u64, stored_bytes: u64) {
    let core = engine.inspect(0);
    assert_eq!(core.reserved_bytes, reserved_bytes);
    assert_eq!(core.stored_bytes, stored_bytes);
}

// Expected owners come from this two-credit/two-buffer fixture, not the candidate's configured
// pool sizes or its own charge arithmetic. Omitting necessary cleanup must fail this observation.
fn is_settled(engine: &Engine, stored_bytes: u64) -> bool {
    let capture = engine.operations();
    let core = engine.inspect(0);
    capture.available == 2
        && capture.buffers_available == 2
        && capture.namespace_owners.iter().all(Option::is_none)
        && core.reserved_bytes == 0
        && core.stored_bytes == stored_bytes
        && engine.uploads().next().is_none()
        && engine.readers().next().is_none()
        && engine.entries().all(|entry| {
            !matches!(
                entry.state(),
                EntryState::Garbage | EntryState::Private | EntryState::Retired
            )
        })
}

fn apply_setup(engine: &mut Engine, returned: Returned) -> PrivateFile<fs::File> {
    let (DiskCompletion::Setup(completion), _store) = returned.into_parts() else {
        panic!("expected setup completion");
    };
    let applied = engine.apply_setup(completion).unwrap();
    assert!(applied.succeeded && applied.delivered);
    applied.private.unwrap()
}

fn setup_probe(
    executor: &mut Executor,
    engine: &mut Engine,
    body_bytes: u64,
) -> (UploadId, EntryId, PrivateFile<fs::File>) {
    let upload = engine.begin_upload(Key::Probe, body_bytes).unwrap();
    let entry = engine.upload(upload).unwrap().entry();
    let job = engine.prepare_setup(upload).unwrap();
    submit(executor, engine, job, DiskJob::Setup);
    let returned = record_next_completion(executor, engine);
    (upload, entry, apply_setup(engine, returned))
}

/// Run one job in isolation, stopping before application so the caller still owns its result.
fn run<P>(
    executor: &mut Executor,
    engine: &mut Engine,
    job: Job<P>,
    wrap: impl FnOnce(Job<P>) -> DiskJob,
) -> Returned {
    let id = submit(executor, engine, job, wrap);
    let returned = record_next_completion(executor, engine);
    assert_eq!(returned.id(), id);
    returned
}

fn cleanup(executor: &mut Executor, engine: &mut Engine, entry: EntryId) {
    let job = engine.prepare_cleanup(entry).unwrap();
    let returned = run(executor, engine, job, DiskJob::Cleanup);
    let (DiskCompletion::Cleanup(completion), _store) = returned.into_parts() else {
        panic!("expected cleanup completion");
    };
    assert!(engine.apply_cleanup(completion).unwrap());
}

fn put(executor: &mut Executor, engine: &mut Engine, body: &[u8]) -> EntryId {
    let (upload, entry, private) = setup_probe(executor, engine, body.len() as u64);
    let job = engine.prepare_write(upload, private, body).unwrap();
    let returned = run(executor, engine, job, DiskJob::Write);
    let (DiskCompletion::Write(completion), _store) = returned.into_parts() else {
        panic!("expected write completion");
    };
    let applied = engine.apply_write(completion).unwrap();
    assert!(applied.delivered);
    assert_eq!(applied.outcome.failure(), None);

    let job = engine.prepare_publication(upload, applied.private).unwrap();
    let returned = run(executor, engine, job, DiskJob::Publish);
    apply_publication(engine, returned, entry);
    entry
}

fn apply_publication(engine: &mut Engine, returned: Returned, entry: EntryId) {
    let (DiskCompletion::Publication(completion), _store) = returned.into_parts() else {
        panic!("expected publication completion");
    };
    assert!(engine.apply_publication(completion).unwrap());
    assert_eq!(engine.lookup(Key::Probe), Some(entry));
}

fn apply_read(engine: &mut Engine, returned: Returned, output: &mut [u8]) -> PinnedRead<fs::File> {
    let (DiskCompletion::Read(completion), _store) = returned.into_parts() else {
        panic!("expected read completion");
    };
    engine.apply_read(completion, output).unwrap().read
}

#[test]
fn unit_executor_settings_bound_workers_and_stack_before_startup() {
    assert_eq!(Settings::default().validate(8), Ok(()));
    for candidate in [
        Settings { workers_max: 0, ..Settings::default() },
        Settings { workers_max: 9, ..Settings::default() },
        Settings { stack_bytes: 0, ..Settings::default() },
        Settings {
            stack_bytes: STACK_BYTES_MAX + 1,
            ..Settings::default()
        },
    ] {
        assert_eq!(candidate.validate(8), Err(Error::Settings));
    }
}

#[test]
#[ignore = "actual threads, files and wake sockets: cargo xtask native"]
fn native_executor_partial_startup_joins_every_started_worker() {
    let store = Store::new();
    let engine = engine(4);
    for fail_spawn_at in 0..4 {
        let hook: Arc<dyn Fn() + Send + Sync> = Arc::new(|| {});
        let controls = Controls {
            fail_spawn_at: Some(fail_spawn_at),
            before_dequeue: Some(Arc::clone(&hook)),
            ..Controls::default()
        };
        assert_eq!(
            Executor::start_inner(&engine, store.files(), settings(4), controls).err(),
            Some(Error::Startup)
        );

        // Every worker clone of the independently supplied hook has retired before failure returns.
        assert_eq!(Arc::strong_count(&hook), 1);
        assert_eq!(Arc::strong_count(&store.files), 1);
    }

    let mut profile = self::engine(8);
    let mut executor = Executor::start(&profile, store.files(), Settings::default()).unwrap();
    put(&mut executor, &mut profile, b"profile");
    assert_eq!(&fs::read(store.probe()).unwrap()[48..], b"profile");
    let credits = profile.operations();
    assert_eq!(credits.available, 8);
    assert_eq!(credits.buffers_available, 8);
    finish(&mut executor, Ok(true));
}

#[test]
#[ignore = "actual threads, files and wake sockets: cargo xtask native"]
fn native_executor_idle_exit_notifies_and_records_broken_wake() {
    for broken_wake in [false, true] {
        let store = Store::new();
        let engine = engine(2);
        let mut executor = Executor::start(&engine, store.files(), settings(1)).unwrap();
        if broken_wake {
            break_wake(&executor);
        }

        executor.stop();
        wait_for_worker_exit(&executor);

        // With no jobs, only the exit guard can notify or detect a broken wake transport.
        assert!(!executor.wake.health.worker_failed.load(Ordering::Acquire));
        if broken_wake {
            assert_eq!(executor.failure(), Some(Error::Wake));
            assert_eq!(executor.join_if_drained(), Err(Error::Wake));
        } else {
            check_exit_wake(&executor);
            assert_eq!(executor.failure(), None);
            assert_eq!(executor.join_if_drained(), Ok(true));
        }
        assert!(executor.workers.is_empty());
        assert!(executor.try_next().unwrap().is_none());
        assert!(is_settled(&engine, 0));
    }
}

#[test]
#[ignore = "actual threads, files and wake sockets: cargo xtask native"]
fn native_executor_outer_unwind_notifies_without_fabricating_job_outcome() {
    let store = Store::new();
    let gate = Gate::new();
    let controls = Controls {
        before_dequeue: Some(Arc::new({
            let hook = Arc::clone(&gate.hook);
            move || {
                hook();
                panic!("injected outer worker unwind");
            }
        })),
        ..Controls::default()
    };
    let (mut engine, mut executor) = store.start(1, controls);
    gate.wait();
    let (_, entry) = submit_setup(&mut executor, &mut engine, Key::Probe);
    let operations = engine.operations();

    gate.open();
    wait_for_worker_exit(&executor);

    // Check health before joining, so join's panic detection cannot mask a missing exit guard.
    assert_eq!(executor.failure(), Some(Error::Worker));
    check_exit_wake(&executor);
    assert!(matches!(executor.try_next(), Err(Error::Disconnected)));
    assert_eq!(executor.returns_reserved, 2);
    assert_eq!(engine.operations(), operations);
    assert_eq!(engine.inspect(0).reserved_bytes, 48);
    assert!(!engine.can_cleanup(entry));
    assert!(!store.private(entry).exists());
    for handle in stop_undrained(&mut executor) {
        assert!(handle.join().is_err());
    }
}

#[test]
#[ignore = "actual threads, files and wake sockets: cargo xtask native"]
fn native_executor_every_credit_has_input_and_both_returns_before_dequeue() {
    let store = Store::new();
    let dequeue = Gate::new();
    let controls = Controls {
        before_dequeue: Some(Arc::clone(&dequeue.hook)),
        ..Controls::default()
    };
    let (mut engine, mut executor) = store.start(1, controls);

    dequeue.wait();
    let first = engine.begin_upload(Key::Probe, 0).unwrap();
    let second = engine.begin_upload(other_key(), 0).unwrap();
    let first_entry = engine.upload(first).unwrap().entry();
    let second_entry = engine.upload(second).unwrap().entry();
    let job = engine.prepare_setup(first).unwrap();
    let first = engine.submit(job, |job| offer_setup(&mut executor, job));
    let reserved = executor.returns_reserved;
    let job = engine.prepare_setup(second).unwrap();
    let second = engine.submit(job, |job| offer_setup(&mut executor, job));
    let before_dequeue = (engine.operations().queued, executor.returns_reserved);

    // Retire the worker before checking either offer or consuming any events. Even a failed
    // second offer must not race store teardown against the first job.
    executor.stop();
    dequeue.open();
    wait_for_worker_exit(&executor);
    let ids = [first.unwrap(), second.unwrap()];
    assert_eq!(reserved, 2);
    assert_eq!(before_dequeue, (2, 4));
    assert!(store.private(first_entry).exists() && store.private(second_entry).exists());
    assert_eq!(executor.failure(), None);
    assert_eq!(executor.returns_reserved, 4);
    assert_eq!(
        (engine.operations().queued, engine.operations().available),
        (2, 0)
    );
    assert!(!executor.join_if_drained().unwrap());

    for id in ids {
        let returned = record_next_completion(&mut executor, &mut engine);
        assert_eq!(returned.id(), id);
        drop(apply_setup(&mut engine, returned));
    }
    assert_eq!(executor.returns_reserved, 0);
    assert_eq!(engine.operations().available, 2);
    finish(&mut executor, Ok(true));
}

#[test]
#[ignore = "actual threads, files and wake sockets: cargo xtask native"]
fn native_executor_stopped_endpoint_returns_the_exact_unissued_job() {
    let store = Store::new();
    let mut engine = engine(2);
    let mut executor = Executor::start(&engine, store.files(), settings(1)).unwrap();
    executor.stop();
    let upload = engine.begin_upload(Key::Probe, 0).unwrap();
    let entry = engine.upload(upload).unwrap().entry();
    let job = rejected_setup(&mut executor, &mut engine, upload);
    assert!(!store.private(entry).exists());
    assert_eq!(
        (executor.returns_reserved, engine.operations().preparing),
        (0, 1)
    );
    engine.rollback_setup(job).unwrap();
    assert_eq!(engine.operations().available, 2);
    finish(&mut executor, Ok(true));
}

#[test]
#[ignore = "actual threads, files and wake sockets: cargo xtask native"]
fn native_executor_partial_write_and_cancelled_generation_settle_then_make_healthy_progress() {
    let store = Store::new();
    let faults = Arc::new(Mutex::new(crate::files::faults::Faults {
        private_write_bytes_before_failure: Some(2),
        ..Default::default()
    }));
    let controls = Controls {
        faults: Some(Arc::clone(&faults)),
        ..Controls::default()
    };
    let (mut engine, mut executor) = store.start(1, controls);

    let (upload, entry, private) = setup_probe(&mut executor, &mut engine, 4);
    let job = engine.prepare_write(upload, private, b"body").unwrap();
    let returned = run(&mut executor, &mut engine, job, DiskJob::Write);
    let old_receipt = returned.receipt();
    assert_eq!(&fs::read(store.private(entry)).unwrap()[48..], b"bo");

    engine.cancel_upload(upload).unwrap();
    let replacement = engine.begin_upload(other_key(), 0).unwrap();
    assert_eq!(upload.slot(), replacement.slot());
    assert_ne!(upload.generation(), replacement.generation());
    assert!(!engine.can_cleanup(entry));
    let pending = engine.operations();
    assert_eq!(pending.awaiting_application, 1);
    assert_eq!(pending.available, 1);
    assert_eq!(pending.buffers_available, 1);
    check_charges(&engine, 48, 52);

    let (DiskCompletion::Write(completion), _store) = returned.into_parts() else {
        panic!("write result");
    };
    let applied = engine.apply_write(completion).unwrap();
    assert!(!applied.delivered);
    assert_eq!(applied.outcome.written_bytes(), 2);
    assert!(applied.outcome.failure().is_some());
    drop(applied.private);
    *faults.lock().unwrap() = Default::default();

    let garbage = engine.cancel_upload(replacement).unwrap();

    // Negative control: with cleanup omitted, balanced free credits alone cannot pass settlement.
    assert!(!is_settled(&engine, 0));
    cleanup(&mut executor, &mut engine, entry);
    assert!(!store.private(entry).exists());
    assert!(!is_settled(&engine, 0));
    cleanup(&mut executor, &mut engine, garbage);
    assert!(is_settled(&engine, 0));
    check_charges(&engine, 0, 0);

    // This body exceeds the injected two-byte allowance, so leaving that fault active must fail.
    let current = put(&mut executor, &mut engine, b"healthy");
    let before_stale = engine.operations();
    assert!(!engine.finished(old_receipt).unwrap());
    assert_eq!(engine.operations(), before_stale);

    let job = engine.prepare_read(Key::Probe).unwrap().unwrap();
    let returned = run(&mut executor, &mut engine, job, DiskJob::Open);
    let read = apply_read(&mut engine, returned, &mut []);
    assert_eq!(engine.reader(read.reader()).unwrap().entry(), current);

    let job = engine.prepare_verification(read).unwrap();
    let returned = run(&mut executor, &mut engine, job, DiskJob::Read);
    let read = apply_read(&mut engine, returned, &mut []);
    assert!(read.is_verified());

    let job = engine.prepare_stream(read).unwrap();
    let mut bytes = [0; 7];
    let returned = run(&mut executor, &mut engine, job, DiskJob::Read);
    let read = apply_read(&mut engine, returned, &mut bytes);
    assert_eq!(&bytes, b"healthy");

    let job = engine.prepare_close(Closing::Read(read)).unwrap().unwrap();
    let returned = run(&mut executor, &mut engine, job, DiskJob::Close);
    let (DiskCompletion::Close(completion), _store) = returned.into_parts() else {
        panic!("expected close completion");
    };
    engine.apply_close(completion).unwrap();
    assert_eq!(engine.entry(current).unwrap().reader_count(), 0);
    assert!(is_settled(&engine, 55));

    let job = engine.prepare_eviction(8).unwrap().unwrap();
    let returned = run(&mut executor, &mut engine, job, DiskJob::Evict);
    let (DiskCompletion::Eviction(completion), _store) = returned.into_parts() else {
        panic!("expected eviction completion");
    };
    assert!(engine.apply_eviction(completion).unwrap());
    assert!(!store.probe().exists());
    assert!(is_settled(&engine, 0));

    finish(&mut executor, Ok(true));
}

#[test]
#[ignore = "actual threads, files and wake sockets: cargo xtask native"]
fn native_executor_missing_and_coalesced_wakes_do_not_hide_owned_results() {
    for suppress in [false, true] {
        let store = Store::new();
        let controls = Controls {
            suppress_wake: suppress,
            ..Controls::default()
        };
        let (mut engine, mut executor) = store.start(1, controls);
        if !suppress {
            let mut writer = &executor.wake.writer;
            let mut saturated = false;
            for _ in 0..512 {
                match writer.write(&[1; 8192]) {
                    Ok(_) => {}
                    Err(error) if error.kind() == io::ErrorKind::WouldBlock => {
                        saturated = true;
                        break;
                    }
                    Err(error) => panic!("fill wake buffer: {error}"),
                }
            }
            assert!(
                saturated,
                "fixture must actually saturate the wake transport"
            );
        }
        let (upload, entry, private) = setup_probe(&mut executor, &mut engine, 0);
        assert_eq!(fs::metadata(store.private(entry)).unwrap().len(), 48);
        assert_eq!(executor.failure(), None);
        drop(private);
        let garbage = engine.cancel_upload(upload).unwrap();
        cleanup(&mut executor, &mut engine, garbage);
        assert_eq!(engine.operations().available, 2);
        finish(&mut executor, Ok(true));
    }
}

#[test]
#[ignore = "actual threads, files and wake sockets: cargo xtask native"]
fn native_executor_broken_wake_stops_admission_but_retains_known_results() {
    let store = Store::new();
    let mut engine = engine(2);
    let mut executor = Executor::start(&engine, store.files(), settings(1)).unwrap();

    break_wake(&executor);
    submit_setup(&mut executor, &mut engine, Key::Probe);
    let deadline = Instant::now() + WAIT_MAX;
    let returned = loop {
        match executor.try_next().unwrap() {
            Some(Event::Started(id)) => engine.executing(id).unwrap(),
            Some(Event::Completed(returned)) => break returned,
            Some(Event::Unknown(_)) => panic!("wake failure is not unknown physical I/O"),
            None => {
                assert!(Instant::now() < deadline);
                thread::yield_now();
            }
        }
    };
    assert_eq!(executor.failure(), Some(Error::Wake));
    assert!(engine.finished(returned.receipt()).unwrap());
    drop(apply_setup(&mut engine, returned));
    let next_upload = engine.begin_upload(other_key(), 0).unwrap();
    let job = rejected_setup(&mut executor, &mut engine, next_upload);
    engine.rollback_setup(job).unwrap();
    assert_eq!(engine.operations().available, 2);
    finish(&mut executor, Err(Error::Wake));
}

#[test]
#[ignore = "actual publication and broken wake socket: cargo xtask native"]
fn native_executor_failed_publication_wake_preserves_matching_success() {
    let store = Store::new();
    let controls = Controls {
        break_publication_wake: true,
        ..Controls::default()
    };
    let (mut engine, mut executor) = store.start(1, controls);
    let (upload, entry, private) = setup_probe(&mut executor, &mut engine, 0);
    let job = engine.prepare_publication(upload, private).unwrap();
    let id = submit(&mut executor, &mut engine, job, DiskJob::Publish);

    let deadline = Instant::now() + WAIT_MAX;
    while executor.failure().is_none() {
        assert!(Instant::now() < deadline, "publication wake did not fail");
        thread::yield_now();
    }
    assert_eq!(executor.failure(), Some(Error::Wake));
    assert!(matches!(executor.try_next().unwrap(), Some(Event::Started(started)) if started == id));
    engine.executing(id).unwrap();
    let Some(Event::Completed(returned)) = executor.try_next().unwrap() else {
        panic!("a failed wake must leave the known publication in the return queue");
    };
    assert_eq!(returned.id(), id);
    assert!(engine.finished(returned.receipt()).unwrap());
    apply_publication(&mut engine, returned, entry);
    finish(&mut executor, Err(Error::Wake));
}

#[test]
#[ignore = "actual threads, files and wake sockets: cargo xtask native"]
fn native_executor_panic_after_rename_retains_unknown_credit_and_conflict() {
    check_unknown_replacement(true);
}

#[test]
#[ignore = "actual threads, files and wake sockets: cargo xtask native"]
fn native_executor_eio_after_rename_retains_unknown_credit_and_conflict() {
    check_unknown_replacement(false);
}

fn check_unknown_replacement(inject_panic: bool) {
    let store = Store::new();
    let target = Arc::new(Mutex::new(None));
    let faults = Arc::new(Mutex::new(crate::files::faults::Faults::default()));
    let controls = Controls {
        faults: Some(Arc::clone(&faults)),
        after_execute: Some(Arc::new({
            let target = Arc::clone(&target);
            move |id| {
                if inject_panic && *target.lock().unwrap() == Some(id) {
                    panic!("injected lost rename result");
                }
            }
        })),
        ..Controls::default()
    };
    let (mut engine, mut executor) = store.start(1, controls);
    let old = put(&mut executor, &mut engine, b"old");
    let (upload, _, private) = setup_probe(&mut executor, &mut engine, 0);
    let job = engine.prepare_publication(upload, private).unwrap();
    let id = job.id();
    *target.lock().unwrap() = Some(id);
    if !inject_panic {
        faults.lock().unwrap().rename_before_eio = Some(true);
    }
    submit(&mut executor, &mut engine, job, DiskJob::Publish);
    check_unknown(&mut executor, &mut engine, id);
    assert_eq!(executor.failure(), Some(Error::Worker));
    assert_eq!(fs::metadata(store.probe()).unwrap().len(), 48);
    assert_eq!(engine.lookup(Key::Probe), Some(old));
    check_charges(&engine, 48, 51);
    assert_eq!(
        (engine.operations().executing, engine.operations().available),
        (1, 1)
    );
    assert_eq!(engine.cancel_upload(upload), Err(Failure::State));
    assert_eq!(
        engine.prepare_read::<fs::File>(Key::Probe).err(),
        Some(OperationError::Core(Failure::Busy))
    );
    let next_upload = engine.begin_upload(other_key(), 0).unwrap();
    let job = rejected_setup(&mut executor, &mut engine, next_upload);
    engine.rollback_setup(job).unwrap();
    assert_eq!(engine.operations().available, 1);
    finish(&mut executor, Err(Error::Worker));
}

#[test]
#[ignore = "actual threads, files and wake sockets: cargo xtask native"]
fn native_executor_last_worker_disconnect_retains_queued_obligations_until_recovery() {
    let store = Store::new();
    let gate = Gate::new();
    let controls = Controls {
        after_started: Some(gate.after_started()),
        after_execute: Some(Arc::new(|_| panic!("injected worker retirement"))),
        ..Controls::default()
    };
    let (mut engine, mut executor) = store.start(1, controls);
    let (first_id, first_entry) = submit_setup(&mut executor, &mut engine, Key::Probe);
    gate.wait();
    let (_, second_entry) = submit_setup(&mut executor, &mut engine, other_key());
    gate.open();
    check_unknown(&mut executor, &mut engine, first_id);
    let deadline = Instant::now() + WAIT_MAX;
    loop {
        match executor.try_next() {
            Err(Error::Disconnected) => break,
            Ok(None) => {
                assert!(Instant::now() < deadline);
                thread::yield_now();
            }
            _ => panic!("queued work unexpectedly returned"),
        }
    }
    assert_eq!(executor.returns_reserved, 2);
    let pending = engine.operations();
    assert_eq!(pending.queued, 1);
    assert_eq!(pending.executing, 1);
    assert_eq!(pending.available, 0);
    assert_eq!(engine.inspect(0).reserved_bytes, 96);
    assert!(!engine.can_cleanup(first_entry) && !engine.can_cleanup(second_entry));
    assert!(store.private(first_entry).exists());
    assert!(!store.private(second_entry).exists());
    for handle in stop_undrained(&mut executor) {
        handle.join().unwrap();
    }
    drop(executor);
    drop(engine);

    // Recovery, not a failed-I/O retry or fabricated returns, resolves this stopped owner.
    let mut recovered = self::engine(2);
    store.files().recover(&mut recovered).unwrap();
    assert!(!store.private(first_entry).exists());
    assert!(is_settled(&recovered, 0));
    let mut executor = Executor::start(&recovered, store.files(), settings(1)).unwrap();
    put(&mut executor, &mut recovered, b"ok");
    assert_eq!(&fs::read(store.probe()).unwrap()[48..], b"ok");
    assert!(is_settled(&recovered, 50));
    finish(&mut executor, Ok(true));
}

#[test]
#[ignore = "actual threads, files and wake sockets: cargo xtask native"]
fn native_executor_owner_disconnect_keeps_store_locked_until_jobs_and_returns_retire() {
    for retains_return in [false, true] {
        let store = Store::new();
        let gate = Gate::new();
        let controls = Controls {
            after_started: Some(gate.after_started()),
            ..Controls::default()
        };
        let (mut engine, mut executor) = store.start(2, controls);
        let (first_id, _) = submit_setup(&mut executor, &mut engine, Key::Probe);
        gate.wait();
        let (second_id, _) = submit_setup(&mut executor, &mut engine, other_key());

        // The second worker completes despite the first worker being held outside the dequeue
        // mutex. Routing must name that job, not the older operation that is still held.
        let mut returned = Some(record_next_completion(&mut executor, &mut engine));
        assert_eq!(returned.as_ref().unwrap().id(), second_id);
        if !retains_return {
            drop(returned.take());
        }
        let pending = engine.operations();
        assert_eq!(pending.executing, 1);
        assert_eq!(pending.awaiting_application, 1);
        assert!(
            pending
                .operations
                .iter()
                .flatten()
                .any(|view| view.operation == first_id)
        );

        // Keep join handles in the test while unwinding the owner. The issued job must retain the
        // store even without a surviving returned completion. Do not resume serving this Engine.
        let handles = stop_undrained(&mut executor);
        drop(store.files);
        let unwound = catch_unwind(AssertUnwindSafe(move || {
            let _owner = executor;
            panic!("injected owner unwind");
        }));
        assert!(unwound.is_err());
        assert!(Files::open(&store.directory.0).is_err());
        gate.open();
        for handle in handles {
            handle.join().unwrap();
        }

        // When retained, the returned descriptor alone must keep the lock after workers retire.
        if retains_return {
            assert!(Files::open(&store.directory.0).is_err());
        }
        drop(returned);
        let recovered_store = Files::open(&store.directory.0).unwrap();
        assert_eq!(engine.operations(), pending);
        assert_eq!(engine.inspect(0).reserved_bytes, 96);
        drop(recovered_store);
    }
}
