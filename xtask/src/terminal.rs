//! Plain progress and diagnostics go to stderr, never into a command's stdout capture.

use std::path::Path;

// Keep path and diagnostic text out of the terminal's control language.
fn printable(text: &str) -> String {
    let mut result = String::new();
    for ch in text.chars() {
        match ch {
            '\'' | '"' | '\\' => result.push(ch),
            _ => result.extend(ch.escape_debug()),
        }
    }
    result
}

/// Escape paths before composing diagnostics that use newlines to separate findings.
pub(super) fn path(value: &Path) -> String {
    printable(&value.to_string_lossy())
}

/// Start a command without dumping its environment or arguments.
pub(super) fn running(name: &str) {
    eprintln!("running  {}", printable(name));
}

/// Report a completed operation, not a verdict on any subsequent checks.
pub(super) fn passed(name: &str, details: &[&str]) {
    let mut row = printable(name);
    for detail in details {
        row.push_str("  ");
        row.push_str(&printable(detail));
    }
    eprintln!("passed   {row}");
}

/// Keep each diagnostic and setup hint on its own line below the failed lane.
pub(super) fn failure(lane: &str, reason: &str) {
    eprintln!("failed   {}", printable(lane));
    for line in reason.lines() {
        eprintln!("  {}", printable(line));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unit_diagnostics_escape_controls_without_changing_printable_paths() {
        assert_eq!(printable("a'b\\c\n\x1b[2J"), "a'b\\c\\n\\u{1b}[2J");
    }
}
