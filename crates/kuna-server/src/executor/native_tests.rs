//! Exercise the executor with real worker threads. Tests control when workers run and check which
//! results reach the driver, including when a wake fails. Each test owns its store, descriptors,
//! wake sockets and workers.

use std::{
    fs,
    path::PathBuf,
    sync::atomic::{AtomicU64, Ordering as AtomicOrdering},
    time::{Duration, Instant},
};

use kuna_core::{Config, EntryId, Failure, Key, UploadId};
use kuna_engine::{Closing, Job, Limits, OperationError, PrivateFile, Rejected, Submission};
use rustix::event::{PollFd, PollFlags, Timespec, poll};

use super::{work::DiskCompletion, *};

static SEQUENCE: AtomicU64 = AtomicU64::new(0);
const WAIT_MAX: Duration = Duration::from_secs(5);

struct Store {
    path: PathBuf,
    files: Option<Arc<Files>>,
}

impl Store {
    fn new() -> Self {
        let sequence = SEQUENCE.fetch_add(1, AtomicOrdering::Relaxed);
        let path =
            std::env::temp_dir().join(format!("kuna-executor-{}-{sequence}", std::process::id()));
        fs::create_dir(&path).unwrap();
        let files = Some(Arc::new(Files::open(&path).unwrap()));
        Self { path, files }
    }

    fn files(&self) -> Arc<Files> {
        Arc::clone(self.files.as_ref().unwrap())
    }

    fn private(&self, entry: EntryId) -> PathBuf {
        self.path
            .join(format!(".upload-{}-{}", entry.slot(), entry.generation()))
    }
}

impl Drop for Store {
    fn drop(&mut self) {
        fs::remove_dir_all(&self.path).unwrap();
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

fn settings(queue_max: usize, workers_max: usize) -> Settings {
    Settings {
        queue_max,
        workers_max,
        ..Settings::default()
    }
}

fn submit<P>(
    engine: &mut Engine,
    executor: &mut Executor,
    job: Job<P>,
    wrap: impl FnOnce(Job<P>) -> DiskJob,
    unwrap: impl FnOnce(DiskJob) -> Job<P>,
) -> Result<OperationId, Rejected<Job<P>>> {
    engine.submit(job, |job| match executor.try_submit(wrap(job)) {
        Ok(()) => Submission::Accepted,
        Err((_, job)) => Submission::Rejected(unwrap(job)),
    })
}

fn setup_job(job: DiskJob) -> kuna_engine::SetupJob<fs::File> {
    let DiskJob::Setup(job) = job else {
        panic!("returned a different job kind");
    };
    job
}

fn publication_job(job: DiskJob) -> kuna_engine::PublicationJob<fs::File> {
    let DiskJob::PublishClosed(job) = job else {
        panic!("returned a different job kind");
    };
    job
}

fn cleanup_job(job: DiskJob) -> kuna_engine::CleanupJob {
    let DiskJob::Cleanup(job) = job else {
        panic!("returned a different job kind");
    };
    job
}

fn write_job(job: DiskJob) -> kuna_engine::WriteJob<fs::File> {
    let DiskJob::Write(job) = job else {
        panic!("returned a different job kind")
    };
    job
}

fn read_job(job: DiskJob) -> kuna_engine::ReadJob<fs::File> {
    match job {
        DiskJob::Open(job) | DiskJob::Read(job) => job,
        _ => panic!("different job kind"),
    }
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

fn applied_setup(
    executor: &mut Executor,
    engine: &mut Engine,
) -> kuna_engine::AppliedUpload<fs::File> {
    let returned = record_next_completion(executor, engine);
    let (DiskCompletion::Setup(completion), _store) = returned.into_parts() else {
        panic!("expected setup completion");
    };
    engine.apply_setup(completion).unwrap()
}

fn finish(executor: &mut Executor, expects_failure: bool) {
    executor.stop();
    let deadline = Instant::now() + WAIT_MAX;
    loop {
        match executor.join_if_drained() {
            Ok(true) => {
                assert!(!expects_failure);
                return;
            }
            Err(Error::Worker | Error::Wake | Error::Disconnected | Error::ReturnCapacity) => {
                assert!(expects_failure);
                return;
            }
            Ok(false) => {
                assert!(Instant::now() < deadline, "workers did not retire");
                thread::yield_now();
            }
            result => panic!("unexpected join result: {result:?}"),
        }
    }
}

// Expected owners come from this two-credit/two-buffer fixture, not the candidate's configured
// pool sizes or its own charge arithmetic. Omitting necessary cleanup must fail this observation.
fn check_settled(engine: &Engine, stored_bytes: u64) -> Result<(), &'static str> {
    let capture = engine.operations();
    let core = engine.inspect(0);
    if capture.available == 2
        && capture.buffers_available == 2
        && capture.namespace_owners.iter().all(Option::is_none)
        && core.reserved_bytes == 0
        && core.stored_bytes == stored_bytes
        && engine.uploads().next().is_none()
        && engine.readers().next().is_none()
        && engine.entries().all(|entry| {
            !matches!(
                entry.state(),
                kuna_core::EntryState::Garbage
                    | kuna_core::EntryState::Private
                    | kuna_core::EntryState::Retired
            )
        })
    {
        Ok(())
    } else {
        Err("temporary ownership has not settled")
    }
}

fn setup(executor: &mut Executor, engine: &mut Engine, upload: UploadId) -> PrivateFile<fs::File> {
    let job = engine.prepare_setup(upload).unwrap();
    submit(engine, executor, job, DiskJob::Setup, setup_job).unwrap();
    let applied = applied_setup(executor, engine);
    assert!(applied.succeeded && applied.delivered);
    applied.private.unwrap()
}

fn cleanup(executor: &mut Executor, engine: &mut Engine, entry: EntryId) {
    let job = engine.prepare_cleanup(entry).unwrap();
    submit(engine, executor, job, DiskJob::Cleanup, cleanup_job).unwrap();
    let (DiskCompletion::Cleanup(completion), _store) =
        record_next_completion(executor, engine).into_parts()
    else {
        panic!("expected cleanup completion");
    };
    assert!(engine.apply_cleanup(completion).unwrap());
}

fn put(executor: &mut Executor, engine: &mut Engine, body: &[u8]) -> EntryId {
    let upload = engine.begin_upload(Key::Probe, body.len() as u64).unwrap();
    let private = setup(executor, engine, upload);
    let job = engine.prepare_write(upload, private, body).unwrap();
    submit(engine, executor, job, DiskJob::Write, write_job).unwrap();
    let (DiskCompletion::Write(completion), _store) =
        record_next_completion(executor, engine).into_parts()
    else {
        panic!("expected write completion");
    };
    let applied = engine.apply_write(completion).unwrap();
    assert!(applied.delivered);
    assert_eq!(applied.outcome.failure(), None);
    let job = engine.prepare_publication(upload, applied.private).unwrap();
    submit(
        engine,
        executor,
        job,
        DiskJob::PublishClosed,
        publication_job,
    )
    .unwrap();
    let (DiskCompletion::Publication(completion), _store) =
        record_next_completion(executor, engine).into_parts()
    else {
        panic!("expected publication completion");
    };
    let applied = engine.apply_publication(completion).unwrap();
    assert!(applied.succeeded);
    assert!(applied.private.is_none());
    engine.lookup(Key::Probe).unwrap()
}

#[test]
fn unit_executor_settings_bound_queue_workers_and_stack_before_startup() {
    assert_eq!(Settings::default().validate(8), Ok(()));
    for candidate in [
        Settings { queue_max: 0, ..Settings::default() },
        Settings { queue_max: 9, ..Settings::default() },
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
            Executor::start_inner(&engine, store.files(), settings(4, 4), controls).err(),
            Some(Error::Startup)
        );

        // Every worker clone of the independently supplied hook has retired before failure returns.
        assert_eq!(Arc::strong_count(&hook), 1);
        assert_eq!(Arc::strong_count(store.files.as_ref().unwrap()), 1);
    }

    let mut profile = self::engine(8);
    let mut executor = Executor::start(&profile, store.files(), Settings::default()).unwrap();
    put(&mut executor, &mut profile, b"profile");
    assert_eq!(
        &fs::read(store.path.join("probe")).unwrap()[48..],
        b"profile"
    );
    assert_eq!(
        (
            profile.operations().available,
            profile.operations().buffers_available
        ),
        (8, 8)
    );
    finish(&mut executor, false);
}

#[test]
#[ignore = "actual threads, files and wake sockets: cargo xtask native"]
fn native_executor_idle_exit_notifies_and_records_broken_wake() {
    for broken_wake in [false, true] {
        let store = Store::new();
        let engine = engine(2);
        let mut executor = Executor::start(&engine, store.files(), settings(2, 1)).unwrap();
        if broken_wake {
            executor
                .wake
                .writer
                .shutdown(std::net::Shutdown::Write)
                .unwrap();
        }

        executor.stop();
        let deadline = Instant::now() + WAIT_MAX;
        while !executor.workers[0].is_finished() {
            assert!(Instant::now() < deadline, "idle worker did not exit");
            thread::yield_now();
        }

        // With no jobs, only the exit guard can notify or detect a broken wake transport.
        assert!(!executor.wake.health.worker_failed.load(Ordering::Acquire));
        if broken_wake {
            assert_eq!(executor.failure(), Some(Error::Wake));
            assert_eq!(executor.join_if_drained(), Err(Error::Wake));
        } else {
            let mut bytes = [0; 2];
            assert_eq!((&executor.wake_reader).read(&mut bytes).unwrap(), 1);
            assert_eq!(bytes[0], 1);
            assert_eq!(executor.failure(), None);
            assert_eq!(executor.join_if_drained(), Ok(true));
        }
        assert!(executor.workers.is_empty());
        assert!(executor.try_next().unwrap().is_none());
        check_settled(&engine, 0).unwrap();
    }
}

#[test]
#[ignore = "actual threads, files and wake sockets: cargo xtask native"]
fn native_executor_outer_unwind_notifies_without_fabricating_job_outcome() {
    let store = Store::new();
    let mut engine = engine(2);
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
    let mut executor =
        Executor::start_inner(&engine, store.files(), settings(2, 1), controls).unwrap();
    gate.wait();
    let upload = engine.begin_upload(Key::Probe, 0).unwrap();
    let entry = engine.upload(upload).unwrap().entry();
    let job = engine.prepare_setup(upload).unwrap();
    submit(&mut engine, &mut executor, job, DiskJob::Setup, setup_job).unwrap();
    let operations = engine.operations();

    gate.open();
    let deadline = Instant::now() + WAIT_MAX;
    while !executor.workers[0].is_finished() {
        assert!(
            Instant::now() < deadline,
            "outer unwind did not retire worker"
        );
        thread::yield_now();
    }

    // Check health before joining, so join's panic detection cannot mask a missing exit guard.
    assert_eq!(executor.failure(), Some(Error::Worker));
    let mut bytes = [0; 2];
    assert_eq!((&executor.wake_reader).read(&mut bytes).unwrap(), 1);
    assert_eq!(bytes[0], 1);
    assert!(matches!(executor.try_next(), Err(Error::Disconnected)));
    assert_eq!(executor.returns_reserved, 2);
    assert_eq!(engine.operations(), operations);
    assert_eq!(engine.inspect(0).reserved_bytes, 48);
    assert!(!engine.can_cleanup(entry));
    assert!(!store.private(entry).exists());
    executor.stop();
    assert_eq!(executor.join_if_drained(), Ok(false));
    for handle in std::mem::take(&mut executor.workers) {
        assert!(handle.join().is_err());
    }
}

#[test]
#[ignore = "actual threads, files and wake sockets: cargo xtask native"]
fn native_executor_rejection_returns_job_and_reserved_returns_survive_owner_backpressure() {
    let store = Store::new();
    let mut engine = engine(2);
    let dequeue = Gate::new();
    let started = Gate::new();
    let (physical, physical_done) = mpsc::sync_channel(2);
    let controls = Controls {
        before_dequeue: Some(Arc::clone(&dequeue.hook)),
        after_started: Some(Arc::new({
            let hook = Arc::clone(&started.hook);
            move |_| hook()
        })),
        after_execute: Some(Arc::new(move |id| physical.send(id).unwrap())),
        ..Controls::default()
    };
    let mut executor =
        Executor::start_inner(&engine, store.files(), settings(1, 1), controls).unwrap();

    dequeue.wait();
    let first = engine.begin_upload(Key::Probe, 0).unwrap();
    let second = engine
        .begin_upload(Key::object(&[b'a'; 64]).unwrap(), 0)
        .unwrap();
    let first_entry = engine.upload(first).unwrap().entry();
    let second_entry = engine.upload(second).unwrap().entry();
    let job = engine.prepare_setup(first).unwrap();
    let first_id = submit(&mut engine, &mut executor, job, DiskJob::Setup, setup_job).unwrap();

    let job = engine.prepare_setup(second).unwrap();
    let rejected_id = job.id();
    let (error, job) = submit(&mut engine, &mut executor, job, DiskJob::Setup, setup_job)
        .unwrap_err()
        .into_parts();
    assert_eq!(error, OperationError::Submission);
    assert_eq!(job.id(), rejected_id);
    assert!(!store.private(second_entry).exists());
    engine.rollback_setup(job).unwrap();
    assert_eq!(engine.operations().available, 1);
    assert_eq!(executor.returns_reserved, 2);

    dequeue.open();
    started.wait();
    let job = engine.prepare_setup(second).unwrap();
    let second_id = submit(&mut engine, &mut executor, job, DiskJob::Setup, setup_job).unwrap();
    assert_eq!(executor.returns_reserved, 4);
    started.open();
    assert_eq!(physical_done.recv_timeout(WAIT_MAX).unwrap(), first_id);
    assert_eq!(physical_done.recv_timeout(WAIT_MAX).unwrap(), second_id);
    assert!(store.private(first_entry).exists() && store.private(second_entry).exists());

    // Retire the worker before consuming anything. This proves both terminal records were sent,
    // not merely that both effects finished just before the second return was enqueued.
    executor.stop();
    let deadline = Instant::now() + WAIT_MAX;
    while !executor.workers[0].is_finished() {
        assert!(
            Instant::now() < deadline,
            "return queue blocked worker retirement"
        );
        thread::yield_now();
    }
    assert_eq!(executor.failure(), None);
    assert_eq!(executor.returns_reserved, 4);
    assert_eq!(
        (engine.operations().queued, engine.operations().available),
        (2, 0)
    );
    assert!(!executor.join_if_drained().unwrap());

    let first_result = applied_setup(&mut executor, &mut engine);
    drop(first_result.private);
    let second_result = applied_setup(&mut executor, &mut engine);
    drop(second_result.private);
    assert_eq!(executor.returns_reserved, 0);
    assert_eq!(engine.operations().available, 2);
    finish(&mut executor, false);
}

#[test]
#[ignore = "actual threads, files and wake sockets: cargo xtask native"]
fn native_executor_partial_write_and_cancelled_generation_settle_then_make_healthy_progress() {
    let store = Store::new();
    let mut engine = engine(2);
    let faults = Arc::new(Mutex::new(crate::files::faults::Faults {
        private_write_bytes_before_failure: Some(2),
        ..Default::default()
    }));
    let controls = Controls {
        faults: Some(Arc::clone(&faults)),
        ..Controls::default()
    };
    let mut executor =
        Executor::start_inner(&engine, store.files(), settings(2, 1), controls).unwrap();

    let upload = engine.begin_upload(Key::Probe, 4).unwrap();
    let entry = engine.upload(upload).unwrap().entry();
    let private = setup(&mut executor, &mut engine, upload);
    let job = engine.prepare_write(upload, private, b"body").unwrap();
    submit(&mut engine, &mut executor, job, DiskJob::Write, write_job).unwrap();

    let returned = record_next_completion(&mut executor, &mut engine);
    let old_receipt = returned.receipt();
    assert_eq!(&fs::read(store.private(entry)).unwrap()[48..], b"bo");

    engine.cancel_upload(upload).unwrap();
    let replacement = engine
        .begin_upload(Key::object(&[b'a'; 64]).unwrap(), 0)
        .unwrap();
    assert_eq!(upload.slot(), replacement.slot());
    assert_ne!(upload.generation(), replacement.generation());
    assert!(!engine.can_cleanup(entry));
    assert_eq!(
        (
            engine.operations().awaiting_application,
            engine.operations().available,
            engine.operations().buffers_available
        ),
        (1, 1, 1)
    );
    assert_eq!(
        (
            engine.inspect(0).reserved_bytes,
            engine.inspect(0).stored_bytes
        ),
        (48, 52)
    );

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
    assert!(check_settled(&engine, 0).is_err());
    cleanup(&mut executor, &mut engine, entry);
    assert!(!store.private(entry).exists());
    assert!(check_settled(&engine, 0).is_err());
    cleanup(&mut executor, &mut engine, garbage);
    check_settled(&engine, 0).unwrap();
    assert_eq!(
        (
            engine.inspect(0).reserved_bytes,
            engine.inspect(0).stored_bytes
        ),
        (0, 0)
    );

    // This body exceeds the injected two-byte allowance, so leaving that fault active must fail.
    let current = put(&mut executor, &mut engine, b"healthy");
    let before_stale = engine.operations();
    assert!(!engine.finished(old_receipt).unwrap());
    assert_eq!(engine.operations(), before_stale);

    let job = engine.prepare_read(Key::Probe).unwrap().unwrap();
    submit(&mut engine, &mut executor, job, DiskJob::Open, read_job).unwrap();
    let (DiskCompletion::Read(completion), _store) =
        record_next_completion(&mut executor, &mut engine).into_parts()
    else {
        panic!("open result");
    };
    let read = engine.apply_read(completion, &mut []).unwrap().read;
    assert_eq!(engine.reader(read.reader()).unwrap().entry(), current);

    let job = engine.prepare_verification(read).unwrap();
    submit(&mut engine, &mut executor, job, DiskJob::Read, read_job).unwrap();
    let (DiskCompletion::Read(completion), _store) =
        record_next_completion(&mut executor, &mut engine).into_parts()
    else {
        panic!("verify result");
    };
    let read = engine.apply_read(completion, &mut []).unwrap().read;
    assert!(read.is_verified());

    let job = engine.prepare_stream(read).unwrap();
    submit(&mut engine, &mut executor, job, DiskJob::Read, read_job).unwrap();
    let (DiskCompletion::Read(completion), _store) =
        record_next_completion(&mut executor, &mut engine).into_parts()
    else {
        panic!("stream result");
    };
    let mut bytes = [0; 7];
    let read = engine.apply_read(completion, &mut bytes).unwrap().read;
    assert_eq!(&bytes, b"healthy");

    let job = engine.prepare_close(Closing::Read(read)).unwrap().unwrap();
    submit(&mut engine, &mut executor, job, DiskJob::Close, |job| {
        let DiskJob::Close(job) = job else {
            panic!("different job kind");
        };
        job
    })
    .unwrap();
    let (DiskCompletion::Close(completion), _store) =
        record_next_completion(&mut executor, &mut engine).into_parts()
    else {
        panic!("close result");
    };
    engine.apply_close(completion).unwrap();
    assert_eq!(engine.entry(current).unwrap().reader_count(), 0);
    assert_eq!(
        (
            engine.operations().available,
            engine.operations().buffers_available
        ),
        (2, 2)
    );
    assert_eq!(engine.inspect(0).stored_bytes, 55);

    let job = engine.prepare_eviction(8).unwrap().unwrap();
    submit(&mut engine, &mut executor, job, DiskJob::Evict, |job| {
        let DiskJob::Evict(job) = job else {
            panic!("different job kind");
        };
        job
    })
    .unwrap();
    let (DiskCompletion::Eviction(completion), _store) =
        record_next_completion(&mut executor, &mut engine).into_parts()
    else {
        panic!("unlink result");
    };
    assert!(engine.apply_eviction(completion).unwrap());
    assert!(!store.path.join("probe").exists());
    check_settled(&engine, 0).unwrap();

    finish(&mut executor, false);
}

#[test]
#[ignore = "actual threads, files and wake sockets: cargo xtask native"]
fn native_executor_missing_and_coalesced_wakes_do_not_hide_owned_results() {
    for suppress in [false, true] {
        let store = Store::new();
        let mut engine = engine(2);
        let mut executor = if suppress {
            Executor::start_inner(
                &engine,
                store.files(),
                settings(2, 1),
                Controls {
                    suppress_wake: true,
                    ..Controls::default()
                },
            )
            .unwrap()
        } else {
            Executor::start(&engine, store.files(), settings(2, 1)).unwrap()
        };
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
        let upload = engine.begin_upload(Key::Probe, 0).unwrap();
        let entry = engine.upload(upload).unwrap().entry();
        let private = setup(&mut executor, &mut engine, upload);
        assert_eq!(fs::metadata(store.private(entry)).unwrap().len(), 48);
        assert_eq!(executor.failure(), None);
        drop(private);
        let garbage = engine.cancel_upload(upload).unwrap();
        cleanup(&mut executor, &mut engine, garbage);
        assert_eq!(engine.operations().available, 2);
        finish(&mut executor, false);
    }
}

#[test]
#[ignore = "actual threads, files and wake sockets: cargo xtask native"]
fn native_executor_broken_wake_stops_admission_but_retains_known_results() {
    let store = Store::new();
    let mut engine = engine(2);
    let mut executor = Executor::start(&engine, store.files(), settings(2, 1)).unwrap();

    // Break the writer itself. Read-side shutdown alone did not make peer writes fail on macOS.
    executor
        .wake
        .writer
        .shutdown(std::net::Shutdown::Write)
        .unwrap();
    let upload = engine.begin_upload(Key::Probe, 0).unwrap();
    let job = engine.prepare_setup(upload).unwrap();
    submit(&mut engine, &mut executor, job, DiskJob::Setup, setup_job).unwrap();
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
    let (DiskCompletion::Setup(completion), _store) = returned.into_parts() else {
        panic!("setup result");
    };
    let applied = engine.apply_setup(completion).unwrap();
    assert!(applied.succeeded);
    drop(applied.private);
    let next_upload = engine
        .begin_upload(Key::object(&[b'a'; 64]).unwrap(), 0)
        .unwrap();
    let job = engine.prepare_setup(next_upload).unwrap();
    let (_, job) = submit(&mut engine, &mut executor, job, DiskJob::Setup, setup_job)
        .unwrap_err()
        .into_parts();
    engine.rollback_setup(job).unwrap();
    assert_eq!(engine.operations().available, 2);
    finish(&mut executor, true);
}

#[test]
#[ignore = "actual publication and broken wake socket: cargo xtask native"]
fn native_executor_failed_publication_wake_preserves_matching_success() {
    let store = Store::new();
    let mut engine = engine(2);
    let controls = Controls {
        break_publication_wake: true,
        ..Controls::default()
    };
    let mut executor =
        Executor::start_controlled(&engine, store.files(), settings(2, 1), controls).unwrap();
    let upload = engine.begin_upload(Key::Probe, 0).unwrap();
    let entry = engine.upload(upload).unwrap().entry();
    let private = setup(&mut executor, &mut engine, upload);
    let job = engine.prepare_publication(upload, private).unwrap();
    let id = submit(
        &mut engine,
        &mut executor,
        job,
        DiskJob::PublishClosed,
        publication_job,
    )
    .unwrap();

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
    let (DiskCompletion::Publication(completion), _store) = returned.into_parts() else {
        panic!("expected publication completion");
    };
    assert!(engine.apply_publication(completion).unwrap().succeeded);
    assert_eq!(engine.lookup(Key::Probe), Some(entry));
    finish(&mut executor, true);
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
    let mut engine = engine(2);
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
    let mut executor =
        Executor::start_inner(&engine, store.files(), settings(2, 1), controls).unwrap();
    let old = put(&mut executor, &mut engine, b"old");
    let upload = engine.begin_upload(Key::Probe, 0).unwrap();
    let private = setup(&mut executor, &mut engine, upload);
    let job = engine.prepare_publication(upload, private).unwrap();
    let id = job.id();
    *target.lock().unwrap() = Some(id);
    if !inject_panic {
        faults.lock().unwrap().rename_before_eio = Some(true);
    }
    submit(
        &mut engine,
        &mut executor,
        job,
        DiskJob::PublishClosed,
        publication_job,
    )
    .unwrap();
    match next(&mut executor) {
        Event::Started(started) => {
            assert_eq!(started, id);
            engine.executing(id).unwrap();
        }
        _ => panic!("missing start"),
    }
    match next(&mut executor) {
        Event::Unknown(unknown) => assert_eq!(unknown, id),
        _ => panic!("unknown rename became a known result"),
    }
    assert_eq!(executor.failure(), Some(Error::Worker));
    assert_eq!(fs::metadata(store.path.join("probe")).unwrap().len(), 48);
    assert_eq!(engine.lookup(Key::Probe), Some(old));
    assert_eq!(
        (
            engine.inspect(0).reserved_bytes,
            engine.inspect(0).stored_bytes
        ),
        (48, 51)
    );
    assert_eq!(
        (engine.operations().executing, engine.operations().available),
        (1, 1)
    );
    assert_eq!(engine.cancel_upload(upload), Err(Failure::State));
    assert_eq!(
        engine.prepare_read::<fs::File>(Key::Probe).err(),
        Some(OperationError::Core(Failure::Busy))
    );
    let next_upload = engine
        .begin_upload(Key::object(&[b'a'; 64]).unwrap(), 0)
        .unwrap();
    let job = engine.prepare_setup(next_upload).unwrap();
    let (_, job) = submit(&mut engine, &mut executor, job, DiskJob::Setup, setup_job)
        .unwrap_err()
        .into_parts();
    engine.rollback_setup(job).unwrap();
    assert_eq!(engine.operations().available, 1);
    finish(&mut executor, true);
}

#[test]
#[ignore = "actual threads, files and wake sockets: cargo xtask native"]
fn native_executor_last_worker_disconnect_retains_queued_obligations_until_recovery() {
    let store = Store::new();
    let mut engine = engine(2);
    let gate = Gate::new();
    let controls = Controls {
        after_started: Some(Arc::new({
            let hook = Arc::clone(&gate.hook);
            move |_| hook()
        })),
        after_execute: Some(Arc::new(|_| panic!("injected worker retirement"))),
        ..Controls::default()
    };
    let mut executor =
        Executor::start_inner(&engine, store.files(), settings(2, 1), controls).unwrap();
    let first = engine.begin_upload(Key::Probe, 0).unwrap();
    let first_entry = engine.upload(first).unwrap().entry();
    let job = engine.prepare_setup(first).unwrap();
    let first_id = submit(&mut engine, &mut executor, job, DiskJob::Setup, setup_job).unwrap();
    gate.wait();
    let second = engine
        .begin_upload(Key::object(&[b'a'; 64]).unwrap(), 0)
        .unwrap();
    let second_entry = engine.upload(second).unwrap().entry();
    let job = engine.prepare_setup(second).unwrap();
    submit(&mut engine, &mut executor, job, DiskJob::Setup, setup_job).unwrap();
    gate.open();
    match next(&mut executor) {
        Event::Started(id) => {
            assert_eq!(id, first_id);
            engine.executing(id).unwrap();
        }
        _ => panic!("missing start"),
    }
    match next(&mut executor) {
        Event::Unknown(id) => assert_eq!(id, first_id),
        _ => panic!("panic became known failure"),
    }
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
    assert_eq!(
        (
            engine.operations().queued,
            engine.operations().executing,
            engine.operations().available
        ),
        (1, 1, 0)
    );
    assert_eq!(engine.inspect(0).reserved_bytes, 96);
    assert!(!engine.can_cleanup(first_entry) && !engine.can_cleanup(second_entry));
    assert!(store.private(first_entry).exists());
    assert!(!store.private(second_entry).exists());
    executor.stop();
    assert!(!executor.join_if_drained().unwrap());
    let handles = std::mem::take(&mut executor.workers);
    for handle in handles {
        handle.join().unwrap();
    }
    drop(executor);
    drop(engine);

    // Recovery, not a failed-I/O retry or fabricated returns, resolves this stopped owner.
    let mut recovered = self::engine(2);
    store.files().recover(&mut recovered).unwrap();
    assert!(!store.private(first_entry).exists());
    check_settled(&recovered, 0).unwrap();
    let mut executor = Executor::start(&recovered, store.files(), settings(2, 1)).unwrap();
    put(&mut executor, &mut recovered, b"ok");
    assert_eq!(&fs::read(store.path.join("probe")).unwrap()[48..], b"ok");
    check_settled(&recovered, 50).unwrap();
    finish(&mut executor, false);
}

#[test]
#[ignore = "actual threads, files and wake sockets: cargo xtask native"]
fn native_executor_owner_disconnect_keeps_store_locked_until_jobs_and_returns_retire() {
    for retains_return in [false, true] {
        let mut store = Store::new();
        let mut engine = engine(2);
        let gate = Gate::new();
        let controls = Controls {
            after_started: Some(Arc::new({
                let hook = Arc::clone(&gate.hook);
                move |_| hook()
            })),
            ..Controls::default()
        };
        let mut executor =
            Executor::start_inner(&engine, store.files(), settings(2, 2), controls).unwrap();
        let first = engine.begin_upload(Key::Probe, 0).unwrap();
        let job = engine.prepare_setup(first).unwrap();
        let first_id = submit(&mut engine, &mut executor, job, DiskJob::Setup, setup_job).unwrap();
        gate.wait();
        let second = engine
            .begin_upload(Key::object(&[b'a'; 64]).unwrap(), 0)
            .unwrap();
        let job = engine.prepare_setup(second).unwrap();
        let second_id = submit(&mut engine, &mut executor, job, DiskJob::Setup, setup_job).unwrap();

        // The second worker completes despite the first worker being held outside the dequeue
        // mutex. Routing must name that job, not the older operation that is still held.
        let mut returned = Some(record_next_completion(&mut executor, &mut engine));
        assert_eq!(returned.as_ref().unwrap().id(), second_id);
        if !retains_return {
            drop(returned.take());
        }
        assert_eq!(
            (
                engine.operations().executing,
                engine.operations().awaiting_application
            ),
            (1, 1)
        );
        assert!(
            engine
                .operations()
                .operations
                .iter()
                .flatten()
                .any(|view| view.operation == first_id)
        );

        // Keep join handles in the test while unwinding the owner. The issued job must retain the
        // store even without a surviving returned completion. Do not resume serving this Engine.
        executor.stop();
        assert!(!executor.join_if_drained().unwrap());
        let handles = std::mem::take(&mut executor.workers);
        drop(store.files.take());
        let unwound = catch_unwind(AssertUnwindSafe(move || {
            let _owner = executor;
            panic!("injected owner unwind");
        }));
        assert!(unwound.is_err());
        assert!(Files::open(&store.path).is_err());
        gate.open();
        for handle in handles {
            handle.join().unwrap();
        }

        // When retained, the returned descriptor alone must keep the lock after workers retire.
        if retains_return {
            assert!(Files::open(&store.path).is_err());
        }
        drop(returned);
        let recovered_store = Files::open(&store.path).unwrap();
        assert_eq!(
            (
                engine.operations().executing,
                engine.operations().awaiting_application
            ),
            (1, 1)
        );
        assert_eq!(engine.inspect(0).reserved_bytes, 96);
        drop(recovered_store);
    }
}
