//! Check libtest selection against the unfiltered workspace inventory before CI runs any Rust tests.

use std::{collections::BTreeSet, process::Command};

use super::{NATIVE_FILTER, SERVER_PACKAGE, SIM_FILTER, UNIT_FILTER, capture_stdout, cargo_test};

const PROTECTED_TEST: &str = "protected_operator_diagnosis";

type Names = BTreeSet<String>;

#[derive(Default)]
struct Listings {
    all: Names,
    ignored: Names,
    unit: Names,
    sim: Names,
    native: Names,
    protected: Names,
}

/// List CI's test binaries without running tests, building release harnesses or listing doctests.
pub(super) fn audit() -> Result<(), String> {
    let server = capture_stdout(
        Command::new("cargo")
            .args(["pkgid", "--offline", "--locked"])
            .args(SERVER_PACKAGE),
    )?;
    let messages = capture_stdout(cargo_test().args([
        "--workspace",
        "--tests",
        "--no-run",
        "--message-format=json-render-diagnostics",
    ]))?;

    let mut listings = Listings::default();
    for line in messages.lines() {
        let message: serde_json::Value = serde_json::from_str(line)
            .map_err(|error| format!("invalid Cargo message: {error}"))?;
        if message["reason"] != "compiler-artifact" || message["profile"]["test"] != true {
            continue;
        }
        let binary = message["executable"]
            .as_str()
            .ok_or("missing Cargo test executable")?;

        list(binary, &[], &mut listings.all)?;
        list(binary, &["--ignored"], &mut listings.ignored)?;
        list(binary, &UNIT_FILTER, &mut listings.unit)?;
        if message["package_id"] == server {
            list(binary, &SIM_FILTER, &mut listings.sim)?;
            list(binary, &NATIVE_FILTER, &mut listings.native)?;
            list(
                binary,
                &[PROTECTED_TEST, "--ignored"],
                &mut listings.protected,
            )?;
        }
    }

    listings.check()?;
    println!(
        "Rust test selections: {} unit, {} sim, {} native, {} protected (opt-in). No tests run.",
        listings.unit.len(),
        listings.sim.len(),
        listings.native.len(),
        listings.protected.len()
    );
    Ok(())
}

fn list(binary: &str, filters: &[&str], names: &mut Names) -> Result<(), String> {
    let listing = capture_stdout(
        Command::new(binary)
            .args(["--list", "--format", "terse"])
            .args(filters),
    )?;
    for line in listing.lines() {
        let name = line
            .strip_suffix(": test")
            .ok_or_else(|| format!("{binary}: unexpected test listing: {line}"))?;

        // Different harnesses may use the same module path and function name.
        if !names.insert(format!("{binary}::{name}")) {
            return Err(format!("{binary}: duplicate test {name}"));
        }
    }
    Ok(())
}

impl Listings {
    fn check(&self) -> Result<(), String> {
        let mut unit = Names::new();
        let mut sim = Names::new();
        let mut native = Names::new();
        let mut protected = Names::new();
        for name in &self.all {
            // libtest matches substrings anywhere in the path. Only the leaf determines the lane.
            let leaf = name
                .rsplit_once("::")
                .map_or(name.as_str(), |(_, leaf)| leaf);
            let lane = match leaf {
                PROTECTED_TEST => &mut protected,
                _ if leaf.starts_with("unit_") => &mut unit,
                _ if leaf.starts_with("sim_") => &mut sim,
                _ if leaf.starts_with("native_") => &mut native,
                _ => return Err(format!("unclassified Rust test: {name}")),
            };
            lane.insert(name.clone());
        }
        if protected.len() != 1 {
            return Err(format!(
                "expected one {PROTECTED_TEST}, found {protected:?}"
            ));
        }

        let ignored = &native | &protected;
        check_selection("ignored", &ignored, &self.ignored)?;
        check_selection("unit", &unit, &self.unit)?;
        check_selection("sim", &sim, &self.sim)?;
        check_selection("native", &native, &self.native)?;
        check_selection("protected", &protected, &self.protected)
    }
}

fn check_selection(lane: &str, expected: &Names, actual: &Names) -> Result<(), String> {
    if expected.is_empty() {
        return Err(format!("empty Rust {lane} inventory"));
    }
    if let Some(name) = expected.difference(actual).next() {
        return Err(format!("Rust {lane} selection missing {name}"));
    }
    if let Some(name) = actual.difference(expected).next() {
        return Err(format!("unexpected Rust {lane} selection: {name}"));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    const UNIT: &str = "server::native_tests::unit_native_settings";
    const SIM: &str = "server::sim_history";
    const NATIVE: &str = "server::native_tests::native_close";
    const PROTECTED: &str = "server::native_tests::protected_operator_diagnosis";

    fn listings() -> Listings {
        Listings {
            all: [UNIT, SIM, NATIVE, PROTECTED].map(String::from).into(),
            ignored: [NATIVE, PROTECTED].map(String::from).into(),
            unit: [UNIT.into()].into(),
            sim: [SIM.into()].into(),
            native: [NATIVE.into()].into(),
            protected: [PROTECTED.into()].into(),
        }
    }

    #[test]
    fn unit_audit_classifies_only_the_leaf_prefix() {
        let mut cases = listings();
        cases.check().unwrap();

        cases
            .all
            .insert("server::native_tests::other_native_close".into());
        assert!(cases.check().unwrap_err().contains("unclassified"));
    }

    #[test]
    fn unit_audit_rejects_an_empty_lane_and_a_wrong_nonempty_filter() {
        let mut cases = listings();
        cases.sim.clear();
        assert!(cases.check().unwrap_err().contains(SIM));
        cases.all.remove(SIM);
        assert!(cases.check().unwrap_err().contains("empty Rust sim"));

        let mut cases = listings();
        cases.unit = cases.sim.clone();
        assert!(cases.check().unwrap_err().contains(UNIT));
    }

    #[test]
    fn unit_audit_checks_ignore_status_independently_of_selection() {
        for name in [NATIVE, PROTECTED] {
            let mut cases = listings();
            cases.ignored.remove(name);
            assert!(cases.check().unwrap_err().contains(name));
        }
        for name in [UNIT, SIM] {
            let mut cases = listings();
            cases.ignored.insert(name.into());
            assert!(cases.check().unwrap_err().contains(name));
        }
    }

    #[test]
    fn unit_audit_requires_every_ordinary_ignored_case_and_excludes_protected() {
        let mut cases = listings();
        let omitted = "server::native_tests::native_read";
        cases.all.insert(omitted.into());
        cases.ignored.insert(omitted.into());
        assert!(cases.check().unwrap_err().contains(omitted));

        let mut cases = listings();
        cases.native.insert(PROTECTED.into());
        assert!(cases.check().unwrap_err().contains(PROTECTED));
    }

    #[test]
    fn unit_audit_requires_one_opt_in_diagnosis() {
        let mut cases = listings();
        cases.all.remove(PROTECTED);
        cases.ignored.remove(PROTECTED);
        cases.protected.clear();
        assert!(cases.check().unwrap_err().contains("expected one"));

        let mut cases = listings();
        cases
            .all
            .insert("other::protected_operator_diagnosis".into());
        assert!(cases.check().unwrap_err().contains("expected one"));
    }
}
