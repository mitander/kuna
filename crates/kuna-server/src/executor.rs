//! Disk workers execute jobs without handling HTTP requests or changing Core metadata.
//!
//! The driver offers a `DiskJob` through Engine's submit callback. Before handing it to a worker,
//! the executor reserves space for two events: `Started`, then `Completed` or `Unknown`. The driver
//! uses only `try_send` and `try_recv` on the queues.
//!
//! A wake byte tells the driver to check the event queue. Drain the wake socket, then check the
//! queue again before polling. Use a finite poll timeout in case a wake never arrives.
//!
//! For an orderly shutdown, stop input, apply known results and join returning workers. Stop
//! admission if a worker fails or can't deliver a result. The server aborts on `Unknown` rather
//! than treating it as a failed operation or retrying it. Engine retains the credit and any fence,
//! pins and charges. Neither `Drop` nor a deadline proves that issued work has finished.

pub(super) mod work;

#[cfg(test)]
mod controlled;

use std::{
    io::{self, Read as _, Write as _},
    mem::DropGuard,
    os::{
        fd::{AsFd as _, BorrowedFd},
        unix::net::UnixStream,
    },
    panic::{AssertUnwindSafe, catch_unwind},
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, Ordering},
        mpsc::{self, Receiver, SyncSender, TryRecvError, TrySendError},
    },
    thread::{self, JoinHandle},
};

use kuna_engine::{Engine, OperationId};

use crate::files::Files;

#[cfg(test)]
pub(super) use self::controlled::DiskExecutor;
pub(super) use self::work::{DiskJob, Returned};

/// The serving driver uses the native executor directly outside test builds.
#[cfg(not(test))]
pub(super) type DiskExecutor = Executor;

const STACK_BYTES_MIN: usize = 64 * 1024;
const STACK_BYTES_MAX: usize = 8 * 1024 * 1024;

/// Startup qualification settings, not supported capacity promises. Queue capacity and worker
/// count must each be nonzero and at most the Engine operation-slot count. The requested stack
/// size is per worker and must be between 64 KiB and 8 MiB inclusive.
#[derive(Clone, Copy)]
pub(super) struct Settings {
    /// Maximum number of jobs waiting for a worker.
    pub(super) queue_max: usize,
    /// Number of worker threads to start.
    pub(super) workers_max: usize,
    /// Requested stack size per worker, in bytes.
    pub(super) stack_bytes: usize,
}

impl Default for Settings {
    fn default() -> Self {
        Self {
            queue_max: 8,
            workers_max: 4,
            stack_bytes: 2 * 1024 * 1024,
        }
    }
}

impl Settings {
    fn validate(self, operations_max: usize) -> Result<(), Error> {
        if self.queue_max == 0
            || self.queue_max > operations_max
            || self.workers_max == 0
            || self.workers_max > operations_max
            || !(STACK_BYTES_MIN..=STACK_BYTES_MAX).contains(&self.stack_bytes)
            || self.workers_max.checked_mul(self.stack_bytes).is_none()
        {
            Err(Error::Settings)
        } else {
            Ok(())
        }
    }
}

/// Static startup/protocol errors. No OS messages or store paths escape through these tags.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(super) enum Error {
    /// Invalid worker, queue or stack bounds, or Engine still owns operations, a pressure
    /// admission, uploads or readers.
    Settings,
    /// Worker handle storage could not be reserved.
    Allocation,
    /// Executor transport or worker startup failed.
    Startup,
    /// A transport endpoint closed unexpectedly.
    Disconnected,
    /// Returns exceeded their reserved transport capacity.
    ReturnCapacity,
    /// Wake notification failed.
    Wake,
    /// A worker failed or could not be joined successfully.
    Worker,
}

/// Rejection returns the exact unissued job for Engine retry or rollback.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(super) enum Pressure {
    /// Input or return capacity is exhausted. The driver can retry the returned job.
    Full,
    /// The executor is not accepting offers. Retain the returned job for rollback or shutdown.
    Stopped,
}

/// Delivered events for one job follow Started then Completed or Unknown. Jobs may interleave.
/// Worker loss can leave accepted work without any notification. Silence doesn't release its credit.
#[expect(
    clippy::large_enum_variant,
    reason = "Return slots own inline resources without per-operation allocation"
)]
pub(super) enum Event {
    /// Start notification for an accepted operation. Physical work may already have finished.
    Started(OperationId),
    /// Known physical result that the driver must still apply.
    Completed(Returned),
    /// The worker cannot report a known result. Do not settle this operation as a failure.
    Unknown(OperationId),
}

#[derive(Default)]
struct Health {
    worker_failed: AtomicBool,
    delivery_failed: AtomicBool,
    return_overflow: AtomicBool,
    wake_failed: AtomicBool,
}

struct Wake {
    writer: UnixStream,
    health: Arc<Health>,
    #[cfg(test)]
    suppress: bool,
}

struct Issued {
    job: DiskJob,
    // Keep this field last so the job drops its descriptors before releasing the store lease.
    store: Arc<Files>,
}

struct Worker {
    jobs: Arc<Mutex<Receiver<Issued>>>,
    events: SyncSender<Event>,
    wake: Arc<Wake>,
    #[cfg(test)]
    controls: Controls,
}

/// A single-owner input/return endpoint. Credits for physical work still belong exclusively to
/// Engine. These reservations bound return transport only and end when each event is received.
/// Dropping this endpoint closes input and detaches workers. Every queued/running/returned job
/// retains the store independently, so owner unwind cannot unlock it beneath filesystem owners.
pub(super) struct Executor {
    jobs: Option<SyncSender<Issued>>,
    events: Receiver<Event>,
    workers: Vec<JoinHandle<()>>,
    wake_reader: UnixStream,
    wake: Arc<Wake>,
    returns_max: usize,
    returns_reserved: usize,
    // Keep startup's store reference until the endpoint's queued completions have been dropped.
    store: Arc<Files>,
}

/// Fixture hooks for observing worker phase boundaries or injecting physical faults.
#[cfg(test)]
#[derive(Clone, Default)]
pub(super) struct Controls {
    /// Zero-based worker spawn index at which to inject startup failure.
    pub(super) fail_spawn_at: Option<usize>,
    /// Hook before a worker attempts to dequeue a job.
    pub(super) before_dequeue: Option<Arc<dyn Fn() + Send + Sync>>,
    /// Hook after sending Started and before executing the identified job.
    pub(super) after_started: Option<Arc<dyn Fn(OperationId) + Send + Sync>>,
    /// Hook after execution and before sending the terminal result.
    pub(super) after_execute: Option<Arc<dyn Fn(OperationId) + Send + Sync>>,
    /// Workers copy these settings before `after_started` on each job. Fault countdowns change
    /// only the worker's local copy.
    pub(super) faults: Option<Arc<Mutex<crate::files::faults::Faults>>>,
    /// Leave the wake socket quiet even when an event is queued.
    pub(super) suppress_wake: bool,
    /// Shut down the notification writer after publication, just before sending its completion.
    pub(super) break_publication_wake: bool,
}

impl Executor {
    /// Starts before admission, after Engine has validated operation/buffer bounds. Recovery's live
    /// values are allowed, pending operations/uploads/readers are not. All workers start or every
    /// started worker is joined before returning failure. Standard-library queue/runtime allocation
    /// may abort on OOM. The fallible worker-handle allocation fails before starting any thread.
    pub(super) fn start(
        engine: &Engine,
        store: Arc<Files>,
        settings: Settings,
    ) -> Result<Self, Error> {
        Self::start_inner(
            engine,
            store,
            settings,
            #[cfg(test)]
            Controls::default(),
        )
    }

    /// Starts real workers with fixture hooks. The startup and ownership rules of
    /// [`Self::start`] still apply.
    #[cfg(test)]
    pub(super) fn start_controlled(
        engine: &Engine,
        store: Arc<Files>,
        settings: Settings,
        controls: Controls,
    ) -> Result<Self, Error> {
        Self::start_inner(engine, store, settings, controls)
    }

    /// Number of workers started with this executor, until the final join drains the handles.
    pub(super) fn worker_count(&self) -> usize {
        self.workers.len()
    }

    /// Nonblocking offer, called only by Engine::submit for this Engine's concrete job. Acceptance
    /// reserves both return records before enqueue. Rejection performs no I/O and returns the job.
    #[expect(
        clippy::result_large_err,
        reason = "Rejection returns the inline unissued job"
    )]
    pub(super) fn try_submit(&mut self, job: DiskJob) -> Result<(), (Pressure, DiskJob)> {
        let Some(sender) = &self.jobs else {
            return Err((Pressure::Stopped, job));
        };
        if self.failure().is_some() {
            return Err((Pressure::Stopped, job));
        }
        if self.returns_reserved + 2 > self.returns_max {
            return Err((Pressure::Full, job));
        }

        self.returns_reserved += 2;
        let issued = Issued { job, store: Arc::clone(&self.store) };
        match sender.try_send(issued) {
            Ok(()) => Ok(()),
            Err(error) => {
                self.returns_reserved -= 2;
                let (pressure, issued) = match error {
                    TrySendError::Full(issued) => (Pressure::Full, issued),
                    TrySendError::Disconnected(issued) => (Pressure::Stopped, issued),
                };
                Err((pressure, issued.job))
            }
        }
    }

    /// Poll this descriptor as a hint. Drain wake hints before the final event-queue check before
    /// blocking, then check events again after a wake. Retain a finite poll timeout. Never clear a
    /// wake after the final queue check without checking the queue again. Wakes cannot settle work.
    pub(super) fn wakeup_fd(&self) -> BorrowedFd<'_> {
        self.wake_reader.as_fd()
    }

    /// Consumes at most 64 wake bytes in one nonblocking read. The event queue remains
    /// authoritative.
    pub(super) fn drain_wakeup(&self) -> Result<(), Error> {
        let mut reader = &self.wake_reader;
        match reader.read(&mut [0; 64]) {
            Ok(0) => Err(Error::Disconnected),
            Ok(_) => Ok(()),
            Err(error)
                if matches!(
                    error.kind(),
                    io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted
                ) =>
            {
                Ok(())
            }
            Err(_) => Err(Error::Disconnected),
        }
    }

    /// Receives one event without waiting. The owner applies Started with Engine::executing, then
    /// known completion receipts/results through Engine. Unknown is fatal/degraded, never failed
    /// I/O. Receipt of an event returns transport capacity only, not Engine's operation credit.
    pub(super) fn try_next(&mut self) -> Result<Option<Event>, Error> {
        match self.events.try_recv() {
            Ok(event) => {
                self.returns_reserved = self
                    .returns_reserved
                    .checked_sub(1)
                    .expect("accepted work reserved its return");
                Ok(Some(event))
            }
            Err(TryRecvError::Empty) => Ok(None),
            Err(TryRecvError::Disconnected)
                if self.jobs.is_none() && self.returns_reserved == 0 =>
            {
                Ok(None)
            }
            Err(TryRecvError::Disconnected) => Err(Error::Disconnected),
        }
    }

    /// Any worker panic or return-delivery failure stops admission. A wake failure also requires
    /// stop-serving rather than treating a missed notification as a settled physical result.
    pub(super) fn failure(&self) -> Option<Error> {
        let health = &self.wake.health;
        if health.return_overflow.load(Ordering::Acquire) {
            Some(Error::ReturnCapacity)
        } else if health.worker_failed.load(Ordering::Acquire) {
            Some(Error::Worker)
        } else if health.delivery_failed.load(Ordering::Acquire) {
            Some(Error::Disconnected)
        } else if health.wake_failed.load(Ordering::Acquire) {
            Some(Error::Wake)
        } else {
            None
        }
    }

    /// Closes submission. Workers continue already accepted jobs until the queue disconnects.
    pub(super) fn stop(&mut self) {
        self.jobs.take();
    }

    /// Joins only after all return events were drained and every worker reports finished. Never
    /// waits for an unfinished syscall. False means draining, not a successful shutdown. The owner
    /// must also settle Engine's known outcomes and retain any unknown obligations independently.
    pub(super) fn join_if_drained(&mut self) -> Result<bool, Error> {
        if self.jobs.is_some()
            || self.returns_reserved != 0
            || self.workers.iter().any(|worker| !worker.is_finished())
        {
            return Ok(false);
        }
        for worker in self.workers.drain(..) {
            if worker.join().is_err() {
                self.wake
                    .health
                    .worker_failed
                    .store(true, Ordering::Release);
            }
        }
        match self.failure() {
            Some(error) => Err(error),
            None => Ok(true),
        }
    }

    fn start_inner(
        engine: &Engine,
        store: Arc<Files>,
        settings: Settings,
        #[cfg(test)] controls: Controls,
    ) -> Result<Self, Error> {
        let capture = engine.operations();
        let operations_max = capture.operations_max;
        settings.validate(operations_max)?;
        if capture.available + capture.retired != operations_max
            || engine.admission_owner().is_some()
            || engine.uploads().next().is_some()
            || engine.readers().next().is_some()
        {
            return Err(Error::Settings);
        }

        let returns_max = operations_max * 2;
        let mut workers = Vec::new();
        workers
            .try_reserve_exact(settings.workers_max)
            .map_err(|_| Error::Allocation)?;
        let (sender, receiver) = mpsc::sync_channel(settings.queue_max);
        let jobs = Arc::new(Mutex::new(receiver));
        let (events, outcomes) = mpsc::sync_channel(returns_max);
        let (wake_reader, writer) = UnixStream::pair().map_err(|_| Error::Startup)?;
        wake_reader
            .set_nonblocking(true)
            .map_err(|_| Error::Startup)?;
        writer.set_nonblocking(true).map_err(|_| Error::Startup)?;
        let wake = Arc::new(Wake {
            writer,
            health: Arc::new(Health::default()),
            #[cfg(test)]
            suppress: controls.suppress_wake,
        });

        for index in 0..settings.workers_max {
            let worker = Worker {
                jobs: Arc::clone(&jobs),
                events: events.clone(),
                wake: Arc::clone(&wake),
                #[cfg(test)]
                controls: controls.clone(),
            };
            let builder = thread::Builder::new()
                .name(format!("kuna-disk-{index}"))
                .stack_size(settings.stack_bytes);
            #[cfg(test)]
            let should_fail = controls.fail_spawn_at == Some(index);
            #[cfg(not(test))]
            let should_fail = false;
            let started = if should_fail {
                Err(io::Error::from(io::ErrorKind::Other))
            } else {
                builder.spawn(move || worker.run())
            };
            match started {
                Ok(handle) => workers.push(handle),
                Err(_) => {
                    // No admission has occurred. Disconnect recv before joining idle workers.
                    drop(sender);
                    for handle in workers {
                        #[expect(
                            clippy::let_underscore_must_use,
                            reason = "Join every idle worker and preserve the original startup failure even if one panicked"
                        )]
                        let _ = handle.join();
                    }
                    return Err(Error::Startup);
                }
            }
        }
        drop(events);
        Ok(Self {
            jobs: Some(sender),
            events: outcomes,
            workers,
            wake_reader,
            wake,
            returns_max,
            returns_reserved: 0,
            store,
        })
    }
}

impl Wake {
    fn notify(&self) {
        #[cfg(test)]
        if self.suppress {
            return;
        }
        let mut writer = &self.writer;
        match writer.write(&[1]) {
            Ok(1) => {}
            Err(error) if error.kind() == io::ErrorKind::WouldBlock => {}
            Err(error) if error.kind() == io::ErrorKind::Interrupted => {
                // A finite owner poll timeout is the fallback, not a retry loop on a worker.
            }
            _ => self.health.wake_failed.store(true, Ordering::Release),
        }
    }
}

impl Worker {
    fn send(&self, event: Event) -> bool {
        // Two records were reserved before this job entered the queue. Full is a protocol
        // contradiction, not normal pressure. Never block while the owner needs these outcomes.
        let delivered = match self.events.try_send(event) {
            Ok(()) => true,
            Err(TrySendError::Full(_)) => {
                self.wake
                    .health
                    .return_overflow
                    .store(true, Ordering::Release);
                false
            }
            Err(TrySendError::Disconnected(_)) => {
                self.wake
                    .health
                    .delivery_failed
                    .store(true, Ordering::Release);
                false
            }
        };
        self.wake.notify();
        delivered
    }

    fn run(self) {
        // Notify the owner even if the worker exits without sending an event. Send the exit wake
        // before the worker drops its queue references.
        let _exit = DropGuard::new(Arc::clone(&self.wake), |wake| {
            if thread::panicking() {
                wake.health.worker_failed.store(true, Ordering::Release);
            }
            wake.notify();
        });

        loop {
            #[cfg(test)]
            if let Some(hook) = &self.controls.before_dequeue {
                hook();
            }

            // Only dequeue is serialized. The receiver guard is dropped before notification/I/O.
            let received = self
                .jobs
                .lock()
                .expect("dequeue mutex is not held across I/O")
                .recv();
            let issued = match received {
                Ok(issued) => issued,
                Err(_) => break,
            };

            #[cfg(test)]
            let break_wake = self.controls.break_publication_wake
                && matches!(issued.job, DiskJob::PublishClosed(_));
            let id = issued.job.id();
            if !self.send(Event::Started(id)) {
                break;
            }

            // A panic leaves the physical outcome unknown. Contain unwinding only to report
            // Unknown and retire the worker, not to retry, report failed I/O, or settle Engine work.
            let outcome = catch_unwind(AssertUnwindSafe(|| {
                #[cfg(test)]
                let _faults = self.controls.faults.as_ref().map(|faults| {
                    let current = *faults.lock().expect("test fault settings remain usable");
                    crate::files::faults::install(current)
                });

                #[cfg(test)]
                if let Some(hook) = &self.controls.after_started {
                    hook(id);
                }
                let returned = issued.job.execute(issued.store);

                #[cfg(test)]
                if let Some(hook) = &self.controls.after_execute {
                    hook(id);
                }
                returned
            }));

            match outcome {
                Ok(Ok(returned)) => {
                    #[cfg(test)]
                    if break_wake {
                        self.wake
                            .writer
                            .shutdown(std::net::Shutdown::Write)
                            .unwrap();
                    }
                    if !self.send(Event::Completed(returned)) {
                        break;
                    }
                }
                Ok(Err(_)) | Err(_) => {
                    self.wake
                        .health
                        .worker_failed
                        .store(true, Ordering::Release);
                    self.send(Event::Unknown(id));
                    break;
                }
            }
        }
    }
}

impl Drop for Executor {
    fn drop(&mut self) {
        // Do not join a potentially stuck syscall in a destructor. Issued and Returned each retain
        // the store while queued, running or awaiting application, including after owner unwind.
        self.stop();
    }
}

#[cfg(test)]
mod native_tests;
