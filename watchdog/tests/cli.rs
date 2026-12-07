mod common;

use std::fs;
use std::process::Command;

use common::Fake;

fn watchdog(fake: &Fake, args: &[&str]) -> (Option<i32>, String) {
    let out = Command::new(env!("CARGO_BIN_EXE_watchdog"))
        .arg("--config")
        .arg(fake.path("config.toml"))
        .args(args)
        .env("USER", "niels")
        .output()
        .unwrap();
    (
        out.status.code(),
        String::from_utf8_lossy(&out.stdout).into_owned(),
    )
}

#[test]
fn pause_exits_0_when_everything_worked() {
    let fake = Fake::new("0.2.0");
    fake.config();
    let (code, stdout) = watchdog(&fake, &["pause", "--reason", "checking"]);
    assert_eq!(code, Some(0), "{stdout}");
    assert!(stdout.starts_with("paused by niels at "), "{stdout}");
}

#[test]
fn pause_exits_3_when_the_marker_failed_but_bootout_ran() {
    let fake = Fake::new("0.2.0");
    fake.config();
    fs::remove_dir(fake.path("marker")).unwrap();
    let (code, stdout) = watchdog(&fake, &["pause"]);
    assert_eq!(code, Some(3), "{stdout}");
    assert_eq!(fake.log("killswitch.log"), "pause\n");
}

#[test]
fn pause_exits_1_when_nothing_took_effect() {
    let fake = Fake::new("0.2.0");
    let record = fake.path("record").display().to_string();
    fake.load(&fake.config_text("").replace(
        &format!(r#"pause = [["{record}", "pause"]]"#),
        &format!(r#"pause = [["{record}", "fail"]]"#),
    ));
    fs::remove_dir(fake.path("marker")).unwrap();
    let (code, stdout) = watchdog(&fake, &["pause"]);
    assert_eq!(code, Some(1), "{stdout}");
}

#[test]
fn resume_when_not_paused_exits_0_and_a_bad_command_line_exits_2() {
    let fake = Fake::new("0.2.0");
    fake.config();
    assert_eq!(
        watchdog(&fake, &["resume"]),
        (Some(0), "not paused\n".into())
    );
    assert_eq!(watchdog(&fake, &["pause", "--why"]).0, Some(2));
}

#[test]
fn a_bare_relative_config_name_loads() {
    let fake = Fake::new("0.2.0");
    fake.config();
    let out = Command::new(env!("CARGO_BIN_EXE_watchdog"))
        .current_dir(fake.dir.path())
        .args(["--config", "config.toml", "status"])
        .output()
        .unwrap();
    assert_eq!(
        out.status.code(),
        Some(0),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
}
