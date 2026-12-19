//! Test-only physical scheduling behind the same disk-executor transport interface.
//!
//! Submission only transfers ownership. Polling returns Started then Completed events without any
//! Engine access. The HTTP driver applies those events through its ordinary completion routing.
//! Real-thread protocol and poll-loop tests use Native, not this controlled scheduler.

use std::{
    collections::VecDeque,
    io::{self, Read as _},
    os::fd::{AsFd as _, BorrowedFd},
    os::unix::net::UnixStream,
    sync::Arc,
};

use super::{DiskJob, Error, Event, Executor, Issued, Pressure, Settings};
use crate::files::Files;

/// Native transport or controlled physical execution. This wrapper exists only in test builds.
/// Production aliases DiskExecutor directly to Executor, with no optional executor or dispatch.
pub(crate) struct DiskExecutor {
    backend: Backend,
    /// Observe the prepared operation on the owner thread before a native worker can start it.
    pub(crate) observe_offer: Option<OfferObserver>,
}

/// Test-only selection by immutable Engine facts, not permission to issue or settle work.
pub(crate) type OfferObserver = Box<dyn Fn(&kuna_engine::Engine, kuna_engine::OperationId) + Send>;

enum Backend {
    Native(Executor),
    Controlled(Controlled),
}

struct Controlled {
    jobs: VecDeque<Issued>,
    events: VecDeque<Event>,
    returns_reserved: usize,
    stopped: bool,
    manual: bool,
    wake_reader: UnixStream,
    _wake_writer: UnixStream,
    store: Arc<Files>,
}

impl Controlled {
    fn execute_next(&mut self) {
        let issued = self.jobs.pop_front().expect("expected a queued disk job");
        self.events.push_back(Event::Started(issued.job.id()));
        self.events.push_back(Event::Completed(
            issued
                .job
                .execute(issued.store)
                .expect("controlled schedules require known outcomes"),
        ));
    }
}

impl From<Executor> for DiskExecutor {
    fn from(executor: Executor) -> Self {
        Self {
            backend: Backend::Native(executor),
            observe_offer: None,
        }
    }
}

impl DiskExecutor {
    /// Starts the native backend by default, with no fixture hooks installed.
    pub(crate) fn start(
        engine: &kuna_engine::Engine,
        store: Arc<Files>,
        settings: Settings,
    ) -> Result<Self, Error> {
        Executor::start(engine, store, settings).map(Self::from)
    }

    /// Creates fixed-capacity test queues. Engine credits still bound work, including when a
    /// fixture replaces an idle Engine with smaller limits. No job executes at submission.
    pub(crate) fn controlled(store: Arc<Files>) -> Self {
        let (wake_reader, wake_writer) = UnixStream::pair().unwrap();
        wake_reader.set_nonblocking(true).unwrap();
        Self {
            observe_offer: None,
            backend: Backend::Controlled(Controlled {
                jobs: VecDeque::with_capacity(kuna_engine::OPERATIONS_MAX),
                events: VecDeque::with_capacity(2 * kuna_engine::OPERATIONS_MAX),
                returns_reserved: 0,
                stopped: false,
                manual: false,
                wake_reader,
                _wake_writer: wake_writer,
                store,
            }),
        }
    }

    /// Controlled execution runs one job at a time. Native fixtures use their configured pool.
    pub(crate) fn worker_count(&self) -> usize {
        match &self.backend {
            Backend::Native(executor) => executor.worker_count(),
            Backend::Controlled(_) => 1,
        }
    }

    /// Offers a job without executing it inline. Rejection returns the exact unissued job.
    #[expect(
        clippy::result_large_err,
        reason = "Rejection returns the exact unissued job"
    )]
    pub(crate) fn try_submit(&mut self, job: DiskJob) -> Result<(), (Pressure, DiskJob)> {
        match &mut self.backend {
            Backend::Native(executor) => executor.try_submit(job),
            Backend::Controlled(executor) => {
                if executor.stopped {
                    return Err((Pressure::Stopped, job));
                }
                if executor.returns_reserved + 2 > 2 * kuna_engine::OPERATIONS_MAX {
                    return Err((Pressure::Full, job));
                }
                executor.returns_reserved += 2;
                executor
                    .jobs
                    .push_back(Issued { job, store: Arc::clone(&executor.store) });
                Ok(())
            }
        }
    }

    /// Executes one controlled job and queues both events for the next driver turn. From here on
    /// only explicit calls execute jobs, so the test can inspect each unapplied physical effect.
    pub(crate) fn execute_next(&mut self) {
        let Backend::Controlled(executor) = &mut self.backend else {
            panic!("native workers schedule their own jobs");
        };
        executor.manual = true;
        executor.execute_next();
    }

    /// Returns the next event. Unless switched to manual execution, the controlled backend fills
    /// an empty event queue by executing one job inline before returning `Started`.
    pub(crate) fn try_next(&mut self) -> Result<Option<Event>, Error> {
        match &mut self.backend {
            Backend::Native(executor) => executor.try_next(),
            Backend::Controlled(executor) => {
                if !executor.manual && executor.events.is_empty() && !executor.jobs.is_empty() {
                    executor.execute_next();
                }

                let event = executor.events.pop_front();
                if event.is_some() {
                    executor.returns_reserved -= 1;
                }
                Ok(event)
            }
        }
    }

    /// Returns the poll hint. The controlled backend leaves it quiet even with queued work.
    pub(crate) fn wakeup_fd(&self) -> BorrowedFd<'_> {
        match &self.backend {
            Backend::Native(executor) => executor.wakeup_fd(),
            Backend::Controlled(executor) => executor.wake_reader.as_fd(),
        }
    }

    /// Drains the backend's wake hint without consuming or applying any event.
    pub(crate) fn drain_wakeup(&self) -> Result<(), Error> {
        match &self.backend {
            Backend::Native(executor) => executor.drain_wakeup(),
            Backend::Controlled(executor) => match (&executor.wake_reader).read(&mut [0; 64]) {
                Err(error)
                    if matches!(
                        error.kind(),
                        io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted
                    ) =>
                {
                    Ok(())
                }
                _ => Err(Error::Wake),
            },
        }
    }

    /// Reports native transport health. The controlled backend has no worker to fail.
    pub(crate) fn failure(&self) -> Option<Error> {
        match &self.backend {
            Backend::Native(executor) => executor.failure(),
            Backend::Controlled(_) => None,
        }
    }

    /// Rejects further offers without discarding already accepted work.
    pub(crate) fn stop(&mut self) {
        match &mut self.backend {
            Backend::Native(executor) => executor.stop(),
            Backend::Controlled(executor) => executor.stopped = true,
        }
    }

    /// Completes transport shutdown once all returns are consumed. Controlled execution has no
    /// threads to join. The driver must still settle Engine outcomes independently.
    pub(crate) fn join_if_drained(&mut self) -> Result<bool, Error> {
        match &mut self.backend {
            Backend::Native(executor) => executor.join_if_drained(),
            Backend::Controlled(executor) => Ok(executor.stopped && executor.returns_reserved == 0),
        }
    }
}
