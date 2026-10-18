//! Allocation measurement only. These counters are observations, never resource-safety premises.
//!
//! This is the only application-owned unsafe code. It forwards each operation unchanged to System.
//! Counts include Rust runtime/library allocation, but exclude libc, stacks, kernel and page cache.
//! Optimizations may eliminate allocations. The counters do not establish a language-wide guarantee.

use std::{
    alloc::{GlobalAlloc, Layout, System},
    sync::atomic::{AtomicU64, Ordering},
};

/// System allocator forwarding with saturating observations of calls and requested bytes.
pub(super) struct Meter;

static CALLS: AtomicU64 = AtomicU64::new(0);
static BYTES: AtomicU64 = AtomicU64::new(0);

/// Samples cumulative `(allocation_calls, requested_bytes)`, not live heap usage.
/// The two relaxed reads are not an atomic pair when other threads allocate concurrently.
pub(super) fn counts() -> (u64, u64) {
    (CALLS.load(Ordering::Relaxed), BYTES.load(Ordering::Relaxed))
}

fn record(size: usize) {
    let _ = CALLS.fetch_update(Ordering::Relaxed, Ordering::Relaxed, |value| {
        Some(value.saturating_add(1))
    });
    let _ = BYTES.fetch_update(Ordering::Relaxed, Ordering::Relaxed, |value| {
        Some(value.saturating_add(size as u64))
    });
}

// SAFETY: This allocator adds only nonallocating, nonpanicking atomic observations. System receives
// the original pointer/layout/size for every call. No operation unwinds or accesses allocated bytes.
unsafe impl GlobalAlloc for Meter {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        record(layout.size());
        // SAFETY: The caller supplies the GlobalAlloc layout, forwarded unchanged.
        unsafe { System.alloc(layout) }
    }

    unsafe fn alloc_zeroed(&self, layout: Layout) -> *mut u8 {
        record(layout.size());
        // SAFETY: Same forwarding obligation as alloc. System initializes the bytes.
        unsafe { System.alloc_zeroed(layout) }
    }

    unsafe fn dealloc(&self, pointer: *mut u8, layout: Layout) {
        // SAFETY: The original System allocation and its original layout reach System unchanged.
        unsafe { System.dealloc(pointer, layout) }
    }

    unsafe fn realloc(&self, pointer: *mut u8, layout: Layout, new_size: usize) -> *mut u8 {
        record(new_size);
        // SAFETY: GlobalAlloc's caller owns a valid allocation and compatible new size.
        unsafe { System.realloc(pointer, layout, new_size) }
    }
}
