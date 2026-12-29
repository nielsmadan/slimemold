use std::fs;
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::time::Duration;

use rustix::fs::Mode;
use watchdog::contract::Pause;
use watchdog::fleet::{self, Site, Stop};
use watchdog::store;

// The umask belongs to the whole process, so this file holds a single test.
#[test]
fn a_restrictive_umask_narrows_the_watchdogs_marker_but_not_the_fleets() {
    let temp = tempfile::tempdir_in(env!("CARGO_TARGET_TMPDIR")).unwrap();
    let marker = temp.path().join("paused");
    let policy = temp.path().join("clock.toml");
    fs::write(
        &policy,
        format!("pause_marker = \"{}\"\n", marker.display()),
    )
    .unwrap();
    fs::set_permissions(&policy, fs::Permissions::from_mode(0o644)).unwrap();
    rustix::process::umask(Mode::from_raw_mode(0o077));
    let mode = || fs::metadata(&marker).unwrap().mode() & 0o7777;

    let pause = Pause {
        by: "admin".into(),
        at: 1_800_000_000,
        reason: None,
    };
    store::write_marker(&marker, &pause).unwrap();
    assert_eq!(mode(), 0o600);

    let site = Site {
        policy: &policy,
        owner: fs::metadata(temp.path()).unwrap().uid(),
        lock_wait: Duration::ZERO,
    };
    let stop = Stop {
        by: "admin".into(),
        at: 1_800_000_000,
        id: "5f0c1d2e3a4b5c6d7e8f9a0b1c2d3e4f".into(),
        reason: None,
        until_boot: false,
    };
    fleet::stop(&site, &stop).unwrap();
    assert_eq!(mode(), 0o644);
}
