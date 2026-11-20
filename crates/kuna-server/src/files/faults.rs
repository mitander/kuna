//! Injected syscall failures for the current native test thread, with no production controls.
//!
//! Injects enumeration, envelope-read/write, body-write, rename and cleanup failures using real files
//! and directory iteration. A guard restores previous settings even if an assertion panics.

use std::{cell::Cell, ffi::CStr};

use kuna_core::ENVELOPE_BYTES;

/// Fault settings for this test thread. Default settings leave syscall results unchanged.
/// The enumeration countdown includes dot and marker records.
#[derive(Clone, Copy, Default)]
pub(crate) struct Faults {
    /// Successful enumeration calls allowed before injecting failure.
    pub(crate) enumeration_calls_before_failure: Option<usize>,
    /// Bytes of the initial envelope to write before injecting failure.
    pub(crate) initial_envelope_prefix_bytes: Option<usize>,
    /// Private body bytes allowed before injecting a write failure.
    pub(crate) private_write_bytes_before_failure: Option<usize>,
    /// Bytes of the final envelope to write before injecting failure.
    pub(crate) final_envelope_prefix_bytes: Option<usize>,
    /// Reject the envelope read instead of reading the file.
    pub(crate) should_fail_envelope_read: bool,
    /// Make the publication rename fail.
    pub(crate) should_fail_rename: bool,
    /// Make removal of the private file fail.
    pub(crate) should_fail_private_unlink: bool,
}

thread_local! {
    static ACTIVE: Cell<Faults> = const { Cell::new(Faults {
        enumeration_calls_before_failure: None,
        initial_envelope_prefix_bytes: None,
        private_write_bytes_before_failure: None,
        final_envelope_prefix_bytes: None,
        should_fail_envelope_read: false,
        should_fail_rename: false,
        should_fail_private_unlink: false,
    }) };
}

/// Restores previous thread-local fault settings on drop, including during unwinding.
pub(crate) struct FaultGuard(Faults);

/// Injects thread-local test failures until the returned guard drops. Production is unaffected.
/// Panics if either failed envelope write would write a complete envelope instead of a prefix.
pub(crate) fn install(faults: Faults) -> FaultGuard {
    for prefix_bytes in [faults.initial_envelope_prefix_bytes, faults.final_envelope_prefix_bytes]
        .into_iter()
        .flatten()
    {
        assert!(
            (prefix_bytes as u64) < ENVELOPE_BYTES,
            "the injected write must leave an incomplete envelope"
        );
    }
    FaultGuard(ACTIVE.replace(faults))
}

/// Counts one directory iteration attempt and returns true once when the countdown reaches zero.
pub(crate) fn should_fail_enumeration() -> bool {
    let mut faults = ACTIVE.get();
    let should_fail = faults.enumeration_calls_before_failure == Some(0);
    faults.enumeration_calls_before_failure = faults
        .enumeration_calls_before_failure
        .and_then(|count| count.checked_sub(1));
    ACTIVE.set(faults);
    should_fail
}

/// Takes the injected partial-write length once. `None` leaves initialization unchanged.
pub(crate) fn take_initial_envelope_prefix() -> Option<usize> {
    let mut faults = ACTIVE.get();
    let prefix = faults.initial_envelope_prefix_bytes.take();
    ACTIVE.set(faults);
    prefix
}

/// Returns the remaining private-body allowance, or `None` for unchanged writes. The adapter
/// caps each offered slice to this allowance and fails without writing when it reaches zero.
pub(crate) fn private_write_remaining() -> Option<usize> {
    ACTIVE.get().private_write_bytes_before_failure
}

/// Debits only the count actually written from the capped slice, which cannot exceed the
/// remaining allowance. The budget persists across writes until the fault guard drops.
pub(crate) fn private_write_completed(written_bytes: usize) {
    let mut faults = ACTIVE.get();
    if let Some(remaining) = &mut faults.private_write_bytes_before_failure {
        *remaining -= written_bytes;
    }
    ACTIVE.set(faults);
}

/// Takes the final-envelope prefix once. The adapter writes it before returning a known error.
pub(crate) fn take_final_envelope_prefix() -> Option<usize> {
    let mut faults = ACTIVE.get();
    let prefix = faults.final_envelope_prefix_bytes.take();
    ACTIVE.set(faults);
    prefix
}

/// Returns whether envelope reads should fail after the caller has opened a real file.
pub(crate) fn should_fail_envelope_read() -> bool {
    ACTIVE.get().should_fail_envelope_read
}

/// Redirects rename to the store directory itself to obtain a real syscall failure, even as root.
/// The private source and original value name remain untouched on this known failure.
pub(crate) fn rename_destination(name: &CStr) -> &CStr {
    if ACTIVE.get().should_fail_rename {
        c"."
    } else {
        name
    }
}

/// Returns whether private-file cleanup should keep failing in this test scope.
pub(crate) fn should_fail_private_unlink() -> bool {
    ACTIVE.get().should_fail_private_unlink
}

impl Drop for FaultGuard {
    fn drop(&mut self) {
        ACTIVE.set(self.0);
    }
}
