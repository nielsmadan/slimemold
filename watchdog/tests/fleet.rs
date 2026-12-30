mod common;

use std::fs::{self, File, FileTimes, Permissions};
use std::os::unix::fs::{MetadataExt, PermissionsExt, symlink};
use std::path::{Path, PathBuf};
use std::process::{Command, Output};
use std::time::Duration;

use serde_json::{Value, json};
use tempfile::TempDir;
use watchdog::fleet::{self, Done, Site, Stop};

const AT: i64 = 1_800_000_000;
const FAR_FUTURE: i64 = 4_000_000_000;
const ID: &str = "5f0c1d2e3a4b5c6d7e8f9a0b1c2d3e4f";
const OTHER_ID: &str = "00112233445566778899aabbccddeeff";

struct Admin {
    _private: TempDir,
    root: PathBuf,
    owner: u32,
}

impl Admin {
    fn new() -> Self {
        // Every directory above the marker is checked, which rules out a world-writable /tmp.
        let private = tempfile::tempdir_in(env!("CARGO_TARGET_TMPDIR")).unwrap();
        let root = private.path().canonicalize().unwrap().join("root");
        for dir in [root.clone(), root.join("marker")] {
            fs::create_dir(&dir).unwrap();
            fs::set_permissions(&dir, Permissions::from_mode(0o755)).unwrap();
        }
        let admin = Self {
            owner: fs::metadata(&root).unwrap().uid(),
            _private: private,
            root,
        };
        admin.set_policy(&admin.marker());
        admin
    }

    fn path(&self, name: &str) -> PathBuf {
        self.root.join(name)
    }

    fn marker(&self) -> PathBuf {
        self.path("marker/paused")
    }

    fn set_policy(&self, marker: &Path) {
        let policy = self.path("clock.toml");
        fs::write(
            &policy,
            format!("pause_marker = \"{}\"\n", marker.display()),
        )
        .unwrap();
        fs::set_permissions(&policy, Permissions::from_mode(0o644)).unwrap();
    }

    fn with<T>(&self, act: impl FnOnce(&Site) -> T) -> T {
        act(&Site {
            policy: &self.path("clock.toml"),
            owner: self.owner,
            lock_wait: Duration::from_secs(20),
        })
    }

    fn stop(&self, stop: &Stop) -> Result<Done, String> {
        self.with(|site| fleet::stop(site, stop))
    }

    fn start(&self) -> Result<Done, String> {
        self.with(fleet::start)
    }

    fn boot(&self, booted_at: i64) -> Result<Done, String> {
        self.with(|site| fleet::boot(site, || Ok(booted_at)))
    }

    fn check(&self) -> Result<Done, String> {
        self.with(|site| fleet::check(site, &self.root))
    }

    fn put(&self, text: &str) {
        fs::write(self.marker(), text).unwrap();
        fs::set_permissions(self.marker(), Permissions::from_mode(0o644)).unwrap();
    }

    fn text(&self) -> String {
        fs::read_to_string(self.marker()).unwrap()
    }

    fn record(&self) -> Value {
        serde_json::from_str(&self.text()).unwrap()
    }

    fn files(&self) -> Vec<String> {
        let mut names: Vec<String> = fs::read_dir(self.path("marker"))
            .unwrap()
            .map(|entry| entry.unwrap().file_name().into_string().unwrap())
            .collect();
        names.sort();
        names
    }
}

fn asked(id: &str, until_boot: bool) -> Stop {
    Stop {
        by: "admin".into(),
        at: AT,
        id: id.into(),
        reason: None,
        until_boot,
    }
}

#[test]
fn stop_writes_the_request_the_contract_describes() {
    let admin = Admin::new();
    let done = admin.stop(&asked(ID, false)).unwrap();
    assert!(done.complete);
    assert!(done.text.contains(ID), "{done:?}");
    assert!(
        done.text
            .contains("`slimemold-fleet start` lifts the pause")
    );
    assert_eq!(
        admin.record(),
        json!({"by": "admin", "at": AT, "reason": null, "request": "shutdown", "id": ID})
    );
    let meta = fs::metadata(admin.marker()).unwrap();
    assert_eq!((meta.mode() & 0o7777, meta.uid()), (0o644, admin.owner));
    assert_eq!(admin.files(), [".paused.lock", "paused"]);
    let lock = fs::metadata(admin.path("marker/.paused.lock")).unwrap();
    assert_eq!(lock.mode() & 0o7777, 0o600);
}

#[test]
fn stop_until_boot_writes_the_marker_the_clock_is_tested_with() {
    let admin = Admin::new();
    let stop = Stop {
        reason: Some("move \"the\" rack\n\\ étage 2".into()),
        ..asked(ID, true)
    };
    let done = admin.stop(&stop).unwrap();
    assert!(done.text.contains("at the next boot"), "{done:?}");
    assert_eq!(admin.text(), common::fixture("shutdown_marker"));
}

#[test]
fn the_watchdog_reads_the_marker_as_the_pause_it_records() {
    let admin = Admin::new();
    admin.stop(&asked(ID, true)).unwrap();
    let pause = watchdog::store::read_marker(&admin.marker(), AT + 60)
        .unwrap()
        .unwrap();
    assert_eq!(
        (pause.by.as_str(), pause.at, pause.reason),
        ("admin", AT, None)
    );
}

#[test]
fn a_second_stop_replaces_the_first_and_says_so() {
    let admin = Admin::new();
    admin.put(&json!({"by": "other\nadmin", "at": AT - 60, "reason": "look\ninto it"}).to_string());
    let done = admin.stop(&asked(ID, false)).unwrap();
    assert!(
        done.text.contains("\nthis replaces an earlier pause\n"),
        "{}",
        done.text
    );
    admin.stop(&asked(OTHER_ID, true)).unwrap();
    assert_eq!(
        (&admin.record()["id"], &admin.record()["until"]),
        (&json!(OTHER_ID), &json!("boot"))
    );
}

#[test]
fn a_stop_replaces_a_symlink_and_leaves_its_target_alone() {
    let admin = Admin::new();
    let target = admin.path("target");
    fs::write(&target, "keep").unwrap();
    symlink(&target, admin.marker()).unwrap();
    admin.stop(&asked(ID, false)).unwrap();
    assert!(fs::symlink_metadata(admin.marker()).unwrap().is_file());
    assert_eq!(fs::read_to_string(&target).unwrap(), "keep");
}

#[test]
fn a_reason_or_a_marker_over_its_limit_is_refused() {
    let admin = Admin::new();
    let with = |by: String, reason: String| Stop {
        by,
        reason: Some(reason),
        ..asked(ID, false)
    };
    admin.stop(&with("a".into(), "é".repeat(500))).unwrap();
    let err = admin.stop(&with("a".into(), "é".repeat(501))).unwrap_err();
    assert_eq!(err, "the reason is longer than 500 characters");

    admin.stop(&with(String::new(), "\"".repeat(500))).unwrap();
    let room = fleet::MARKER_LIMIT - admin.text().len();
    admin
        .stop(&with("a".repeat(room), "\"".repeat(500)))
        .unwrap();
    let full = admin.text();
    assert_eq!(full.len(), fleet::MARKER_LIMIT);
    let err = admin
        .stop(&with("a".repeat(room + 1), "\"".repeat(500)))
        .unwrap_err();
    assert!(err.contains("would take 4097 bytes"), "{err}");
    assert_eq!(admin.text(), full);
}

#[test]
fn a_failed_stop_keeps_the_marker_and_leaves_no_temporary_file() {
    let admin = Admin::new();
    fs::create_dir(admin.marker()).unwrap();
    let err = admin.stop(&asked(ID, false)).unwrap_err();
    assert!(
        err.ends_with("; the earlier marker still pauses starts"),
        "{err}"
    );
    assert_eq!(admin.files(), [".paused.lock", "paused"]);
}

#[test]
fn start_lifts_any_pause_and_can_be_repeated() {
    let admin = Admin::new();
    admin.stop(&asked(ID, false)).unwrap();
    assert!(
        admin
            .start()
            .unwrap()
            .text
            .starts_with("the pause is lifted")
    );
    assert!(!admin.marker().exists());
    assert_eq!(admin.start().unwrap().text, "not paused");
    admin.put("");
    assert!(admin.start().unwrap().complete);
    assert!(!admin.marker().exists());
}

#[test]
fn a_boot_lifts_only_a_pause_set_before_it() {
    let admin = Admin::new();
    assert_eq!(admin.boot(FAR_FUTURE).unwrap().text, "not paused");
    for record in [
        json!({"by": "admin", "at": AT, "reason": null, "until": "boot"}),
        json!({"by": "admin", "at": AT, "reason": null, "id": ID, "request": "shutdown", "until": "boot"}),
    ] {
        admin.put(&record.to_string());
        let latest = fs::metadata(admin.marker()).unwrap().ctime().max(AT);
        for booted_at in [latest - 60, latest] {
            assert_eq!(
                admin.boot(booted_at).unwrap().text,
                "the pause stays: it does not clearly predate this boot"
            );
            assert_eq!(admin.record(), record);
        }
        assert_eq!(
            admin.boot(latest + 1).unwrap().text,
            "lifted the pause of 2027-01-15T08:00:00Z, set until boot"
        );
        assert!(!admin.marker().exists());
    }
}

#[test]
fn a_backdated_file_does_not_make_an_earlier_record_older() {
    let admin = Admin::new();
    admin.put(&json!({"by": "admin", "at": 1000, "reason": null, "until": "boot"}).to_string());
    let old = std::time::UNIX_EPOCH + Duration::from_secs(1000);
    File::options()
        .write(true)
        .open(admin.marker())
        .unwrap()
        .set_times(FileTimes::new().set_modified(old))
        .unwrap();
    admin.boot(2000).unwrap();
    assert!(admin.marker().exists());
}

#[test]
fn a_boot_keeps_what_was_not_plainly_set_until_boot() {
    let admin = Admin::new();
    let long = json!({"by": "admin", "at": AT, "reason": "x".repeat(4096), "until": "boot"});
    for (text, why) in [
        (String::new(), "the marker is not one JSON object"),
        (
            "[\"until\", \"boot\"]".into(),
            "the marker is not one JSON object",
        ),
        (
            long.to_string(),
            "the marker cannot be read: longer than 4096 bytes",
        ),
        (
            json!({"by": "admin", "at": AT, "reason": null}).to_string(),
            "it was not set until boot",
        ),
        (
            json!({"by": "admin", "at": AT, "reason": null, "until": "Boot"}).to_string(),
            "its `until` is not one this version knows",
        ),
    ] {
        admin.put(&text);
        assert_eq!(
            admin.boot(FAR_FUTURE).unwrap(),
            Done {
                text: format!("the pause stays: {why}"),
                complete: true
            }
        );
        assert_eq!(admin.text(), text);
    }
}

#[test]
fn a_boot_keeps_a_marker_others_could_have_written_or_that_is_no_file() {
    let admin = Admin::new();
    admin.stop(&asked(ID, true)).unwrap();
    fs::set_permissions(admin.marker(), Permissions::from_mode(0o664)).unwrap();
    let kept = admin.boot(FAR_FUTURE).unwrap().text;
    assert!(
        kept.contains("must not be writable by group or others"),
        "{kept}"
    );

    fs::rename(admin.marker(), admin.path("real")).unwrap();
    symlink(admin.path("real"), admin.marker()).unwrap();
    let kept = admin.boot(FAR_FUTURE).unwrap().text;
    assert!(
        kept.starts_with("the pause stays: the marker cannot be read"),
        "{kept}"
    );
    assert!(admin.path("real").exists());
}

#[test]
fn a_boot_that_cannot_be_identified_keeps_the_marker_and_fails() {
    let admin = Admin::new();
    admin.stop(&asked(ID, true)).unwrap();
    let result = admin.with(|site| fleet::boot(site, || Err("no sysctl".into())));
    assert_eq!(result, Err("no sysctl".into()));
    assert!(admin.marker().exists());
}

#[test]
fn a_directory_others_can_change_is_refused_and_none_is_created() {
    let admin = Admin::new();
    let refused = |why: &str| {
        for result in [
            admin.stop(&asked(ID, false)),
            admin.start(),
            admin.boot(FAR_FUTURE),
            admin.check(),
        ] {
            let err = result.unwrap_err();
            assert!(err.contains(why), "{err}");
        }
    };
    fs::create_dir(admin.path("open")).unwrap();
    fs::create_dir(admin.path("open/marker")).unwrap();
    fs::set_permissions(admin.path("open"), Permissions::from_mode(0o777)).unwrap();
    admin.set_policy(&admin.path("open/marker/paused"));
    refused("open: must not be writable by group or others");

    symlink(admin.path("marker"), admin.path("open/link")).unwrap();
    symlink(admin.path("open/link"), admin.path("alias")).unwrap();
    admin.set_policy(&admin.path("alias/paused"));
    refused("open: must not be writable by group or others");

    symlink("loop", admin.path("loop")).unwrap();
    admin.set_policy(&admin.path("loop/paused"));
    refused("too many symlinks");

    admin.set_policy(&admin.path("absent/paused"));
    refused("absent: No such file or directory");
    assert!(!admin.path("absent").exists());

    admin.set_policy(&admin.marker());
    fs::set_permissions(admin.path("clock.toml"), Permissions::from_mode(0o666)).unwrap();
    refused("clock.toml: must not be writable by group or others");
    assert_eq!(admin.files(), Vec::<String>::new());
}

#[test]
fn a_directory_of_another_user_is_refused() {
    let admin = Admin::new();
    let result = fleet::start(&Site {
        policy: &admin.path("clock.toml"),
        owner: admin.owner + 1,
        lock_wait: Duration::ZERO,
    });
    let err = result.unwrap_err();
    assert!(err.contains("must be owned by root"), "{err}");
}

#[test]
fn a_trusted_symlink_leads_to_the_marker() {
    let admin = Admin::new();
    symlink("marker", admin.path("alias")).unwrap();
    admin.set_policy(&admin.path("alias/paused"));
    admin.stop(&asked(ID, false)).unwrap();
    assert_eq!(admin.record()["id"], ID);
}

#[test]
fn a_command_that_cannot_get_its_turn_changes_nothing() {
    let admin = Admin::new();
    admin.stop(&asked(ID, false)).unwrap();
    let held = File::options()
        .write(true)
        .open(admin.path("marker/.paused.lock"))
        .unwrap();
    held.lock().unwrap();
    let site = Site {
        policy: &admin.path("clock.toml"),
        owner: admin.owner,
        lock_wait: Duration::from_millis(100),
    };
    for result in [
        fleet::stop(&site, &asked(OTHER_ID, false)),
        fleet::start(&site),
        fleet::boot(&site, || Ok(FAR_FUTURE)),
    ] {
        assert!(result.unwrap_err().contains("still running"));
    }
    assert_eq!(admin.record()["id"], ID);
}

#[test]
fn a_stop_waits_while_a_boot_decides() {
    let admin = Admin::new();
    admin.stop(&asked(ID, true)).unwrap();
    let site = Site {
        policy: &admin.path("clock.toml"),
        owner: admin.owner,
        lock_wait: Duration::ZERO,
    };
    let lifted = fleet::boot(&site, || {
        let hurried = fleet::stop(&site, &asked(OTHER_ID, false));
        assert!(hurried.unwrap_err().contains("still running"));
        Ok(FAR_FUTURE)
    });
    assert!(lifted.unwrap().text.starts_with("lifted"));
    assert!(!admin.marker().exists());
}

#[test]
fn a_boot_keeps_a_marker_another_program_wrote_while_it_decided() {
    let admin = Admin::new();
    admin.stop(&asked(ID, true)).unwrap();
    let result = admin.with(|site| {
        fleet::boot(site, || {
            fs::remove_file(admin.marker()).unwrap();
            admin.put("newer");
            Ok(FAR_FUTURE)
        })
    });
    assert!(result.unwrap_err().contains("a newer pause was set"));
    assert_eq!(admin.text(), "newer");
}

#[test]
fn a_check_says_whether_starts_are_paused_and_creates_nothing() {
    let admin = Admin::new();
    let ready = |state: &str| Done {
        text: format!("ready: the marker is {}; {state}", admin.marker().display()),
        complete: true,
    };
    assert_eq!(admin.check().unwrap(), ready("not paused"));
    assert_eq!(admin.files(), Vec::<String>::new());
    admin.put("anything");
    assert_eq!(admin.check().unwrap(), ready("paused"));
    assert_eq!(admin.files(), ["paused"]);
}

#[test]
fn a_check_refuses_what_only_the_owner_can_reach() {
    let admin = Admin::new();
    fs::create_dir_all(admin.path("above/marker")).unwrap();
    admin.set_policy(&admin.path("above/marker/paused"));
    for (name, closed, open) in [
        ("clock.toml", 0o600, [0o640, 0o604]),
        ("above", 0o700, [0o710, 0o701]),
        ("above", 0o744, [0o750, 0o705]),
        ("above/marker", 0o711, [0o750, 0o705]),
        ("above/marker", 0o741, [0o755, 0o755]),
    ] {
        let set =
            |mode| fs::set_permissions(admin.path(name), Permissions::from_mode(mode)).unwrap();
        set(closed);
        let err = admin.check().unwrap_err();
        assert_eq!(
            err,
            format!(
                "{}: its mode lets only its owner in, so the clock cannot use it",
                admin.path(name).display()
            )
        );
        for mode in open {
            set(mode);
            admin.check().unwrap();
        }
        set(0o755);
    }
}

#[test]
fn a_check_refuses_a_policy_it_cannot_use() {
    let admin = Admin::new();
    let policy = admin.path("clock.toml");
    let refused = |why: &str| {
        let err = admin.check().unwrap_err();
        assert!(err.contains(why), "{err}");
    };
    fs::write(&policy, "clock_recipients = [\"example\"]\n").unwrap();
    refused("pause_marker: expected a path string");
    fs::write(&policy, "#".repeat(65_537)).unwrap();
    refused("clock.toml: longer than 65536 bytes");
    fs::write(&policy, b"\xff").unwrap();
    refused("clock.toml: invalid utf-8");
    fs::remove_file(&policy).unwrap();
    refused("clock.toml: No such file");
    make_fifo(&policy);
    refused("clock.toml: not a regular file");
    fs::remove_file(&policy).unwrap();
    symlink("elsewhere", &policy).unwrap();
    refused("clock.toml: Too many levels of symbolic links");
}

fn make_fifo(path: &Path) {
    assert!(
        Command::new("/usr/bin/mkfifo")
            .arg(path)
            .status()
            .unwrap()
            .success()
    );
}

#[test]
fn a_stop_replaces_a_marker_it_could_not_read() {
    let admin = Admin::new();
    let replaced = || {
        let done = admin.stop(&asked(ID, false)).unwrap();
        assert!(done.text.contains("this replaces an earlier pause"));
        assert_eq!(admin.record()["id"], ID);
        fs::remove_file(admin.marker()).unwrap();
    };
    for raw in [&b""[..], b"\xff\xfe", b"{", &vec![b'x'; 100_000]] {
        fs::write(admin.marker(), raw).unwrap();
        replaced();
    }
    symlink("/dev/zero", admin.marker()).unwrap();
    replaced();
    make_fifo(&admin.marker());
    replaced();

    make_fifo(&admin.marker());
    assert_eq!(
        admin.boot(FAR_FUTURE).unwrap().text,
        "the pause stays: the marker cannot be read: not a regular file"
    );
}

fn command(args: &[&str]) -> Output {
    assert!(
        !rustix::process::geteuid().is_root(),
        "as root this would act on the real marker"
    );
    Command::new(env!("CARGO_BIN_EXE_slimemold-fleet"))
        .args(args)
        .output()
        .unwrap()
}

#[test]
fn without_root_every_command_is_refused() {
    for args in [
        &["stop"][..],
        &["stop", "--until-boot", "moving"],
        &["start"],
        &["boot"],
        &["check"],
    ] {
        let out = command(args);
        assert_eq!(out.status.code(), Some(1));
        assert_eq!(out.stdout, b"");
        assert_eq!(
            String::from_utf8_lossy(&out.stderr),
            "slimemold-fleet: run it as root, for example through sudo\n"
        );
    }
}

#[test]
fn a_command_line_it_does_not_know_is_a_usage_error() {
    for args in [
        &[][..],
        &["pause"],
        &["stop", "--force"],
        &["stop", "moving", "--until-boot"],
        &["stop", "two", "words"],
        &["start", "now"],
        &["boot", "--marker", "/tmp/paused"],
    ] {
        let out = command(args);
        assert_eq!(out.status.code(), Some(2), "{args:?}");
        assert!(String::from_utf8_lossy(&out.stderr).starts_with("usage: slimemold-fleet"));
    }
    let help = command(&["--help"]);
    assert_eq!(help.status.code(), Some(0));
    assert!(String::from_utf8_lossy(&help.stdout).starts_with("usage: slimemold-fleet"));
}

#[test]
fn request_ids_are_fresh_and_this_boot_has_a_time() {
    let (first, second) = (fleet::fresh_id().unwrap(), fleet::fresh_id().unwrap());
    assert_ne!(first, second);
    assert!(
        first.len() == 32
            && first
                .bytes()
                .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
    );
    let booted_at = fleet::system_boot().unwrap();
    assert!((1..watchdog::timefmt::now()).contains(&booted_at));
}
