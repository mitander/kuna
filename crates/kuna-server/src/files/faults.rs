//! Test-only syscall failures, scoped to the native test thread. No production control exists.
//!
//! Only three local-storage boundaries are injectable. Real directory iteration and file ownership
//! remain in the adapter. A guard restores the previous settings even if an assertion unwinds.

use std::cell::Cell;

/// Test-thread fault settings. Empty settings forward every ordinary syscall outcome.
/// The enumeration countdown includes dot and marker records.
#[derive(Clone, Copy, Default)]
pub(crate) struct Faults {
    pub(crate) enumeration_after: Option<usize>,
    pub(crate) initial_envelope_prefix_bytes: Option<usize>,
    pub(crate) private_unlink: bool,
}

thread_local! {
    static ACTIVE: Cell<Faults> = const { Cell::new(Faults {
        enumeration_after: None,
        initial_envelope_prefix_bytes: None,
        private_unlink: false,
    }) };
}

/// Restores previous thread-local fault settings on drop, including during unwinding.
pub(crate) struct Reset(Faults);

/// Installs scoped test outcomes without changing other threads or production execution.
/// Panics if the failed initial write would leave a complete envelope instead of a partial prefix.
pub(crate) fn install(faults: Faults) -> Reset {
    if let Some(prefix_bytes) = faults.initial_envelope_prefix_bytes {
        assert!(
            prefix_bytes < 48,
            "the injected write must leave an incomplete envelope"
        );
    }
    Reset(ACTIVE.replace(faults))
}

/// Consumes an iterator-attempt credit, returning true once when the configured countdown expires.
pub(crate) fn enumeration_fails() -> bool {
    let mut faults = ACTIVE.get();
    let failed = faults.enumeration_after == Some(0);
    faults.enumeration_after = faults
        .enumeration_after
        .and_then(|count| count.checked_sub(1));
    ACTIVE.set(faults);
    failed
}

/// Consumes the one-shot incomplete-write prefix, or leaves ordinary initialization enabled.
pub(crate) fn initial_envelope_prefix() -> Option<usize> {
    let mut faults = ACTIVE.get();
    let prefix = faults.initial_envelope_prefix_bytes.take();
    ACTIVE.set(faults);
    prefix
}

/// Keeps cleanup failing for as long as the current test scope retains that fault setting.
pub(crate) fn private_unlink_fails() -> bool {
    ACTIVE.get().private_unlink
}

impl Drop for Reset {
    fn drop(&mut self) {
        ACTIVE.set(self.0);
    }
}
