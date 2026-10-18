//! Test-only syscall failures, scoped to the native test thread. No production control exists.
//!
//! Only three local-storage boundaries are injectable. Real directory iteration and file ownership
//! remain in the adapter. A guard restores the previous settings even if an assertion unwinds.

use std::cell::Cell;

use kuna_core::ENVELOPE_BYTES;

/// Test-thread fault settings. Empty settings forward every ordinary syscall outcome.
/// The enumeration countdown includes dot and marker records.
#[derive(Clone, Copy, Default)]
pub(crate) struct Faults {
    pub(crate) enumeration_calls_before_failure: Option<usize>,
    pub(crate) initial_envelope_prefix_bytes: Option<usize>,
    pub(crate) should_fail_private_unlink: bool,
}

thread_local! {
    static ACTIVE: Cell<Faults> = const { Cell::new(Faults {
        enumeration_calls_before_failure: None,
        initial_envelope_prefix_bytes: None,
        should_fail_private_unlink: false,
    }) };
}

/// Restores previous thread-local fault settings on drop, including during unwinding.
pub(crate) struct FaultGuard(Faults);

/// Installs scoped test outcomes without changing other threads or production execution.
/// Panics if the failed initial write would leave a complete envelope instead of a partial prefix.
pub(crate) fn install(faults: Faults) -> FaultGuard {
    if let Some(prefix_bytes) = faults.initial_envelope_prefix_bytes {
        assert!(
            prefix_bytes < ENVELOPE_BYTES as usize,
            "the injected write must leave an incomplete envelope"
        );
    }
    FaultGuard(ACTIVE.replace(faults))
}

/// Consumes an iterator-attempt credit, returning true once when the configured countdown expires.
pub(crate) fn should_fail_enumeration() -> bool {
    let mut faults = ACTIVE.get();
    let should_fail = faults.enumeration_calls_before_failure == Some(0);
    faults.enumeration_calls_before_failure = faults
        .enumeration_calls_before_failure
        .and_then(|count| count.checked_sub(1));
    ACTIVE.set(faults);
    should_fail
}

/// Consumes the one-shot incomplete-write prefix, or leaves ordinary initialization enabled.
pub(crate) fn take_initial_envelope_prefix() -> Option<usize> {
    let mut faults = ACTIVE.get();
    let prefix = faults.initial_envelope_prefix_bytes.take();
    ACTIVE.set(faults);
    prefix
}

/// Keeps cleanup failing for as long as the current test scope retains that fault setting.
pub(crate) fn should_fail_private_unlink() -> bool {
    ACTIVE.get().should_fail_private_unlink
}

impl Drop for FaultGuard {
    fn drop(&mut self) {
        ACTIVE.set(self.0);
    }
}
