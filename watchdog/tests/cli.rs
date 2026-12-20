mod common;

use std::fs;
use std::os::unix::fs::symlink;
use std::process::{Command, Output};

use common::Fake;
use serde_json::{Value, json};

fn watchdog(fake: &Fake, args: &[&str]) -> (Option<i32>, String) {
    let out = invoke(fake, args);
    (
        out.status.code(),
        String::from_utf8_lossy(&out.stdout).into_owned(),
    )
}

fn invoke(fake: &Fake, args: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_watchdog"))
        .arg("--config")
        .arg(fake.path("config.toml"))
        .args(args)
        .env("USER", "niels")
        .output()
        .unwrap()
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

#[test]
fn status_and_resume_distinguish_an_unavailable_directory_from_an_empty_directory() {
    let fake = Fake::new("0.2.0");
    fake.config();
    fs::remove_dir(fake.path("marker")).unwrap();

    let (exit, status) = watchdog(&fake, &["status"]);
    assert_eq!(exit, Some(0));
    assert!(
        status.starts_with("kill switch: unknown (work held)\n"),
        "{status}"
    );
    assert!(
        status.contains("cannot verify pause marker directory"),
        "{status}"
    );
    for dangling_parent in [false, true] {
        if dangling_parent {
            symlink("offline", fake.path("marker")).unwrap();
        }
        let (exit, status) = watchdog(&fake, &["status", "--json"]);
        assert_eq!(exit, Some(0));
        let status: Value = serde_json::from_str(&status).unwrap();
        assert_eq!(
            (
                &status["schema_version"],
                &status["paused"]["by"],
                &status["stage"]
            ),
            (&json!(1), &json!("unknown"), &json!("cant_judge"))
        );
        let error = status["pause_error"].as_str().unwrap();
        assert!(
            error.starts_with("cannot verify pause marker directory"),
            "{error}"
        );

        let resume = invoke(&fake, &["resume"]);
        assert_eq!(resume.status.code(), Some(1));
        assert_eq!(
            String::from_utf8_lossy(&resume.stderr).trim_end(),
            format!("watchdog: {error}")
        );
        assert_eq!(resume.stdout, b"");
        assert_eq!(fake.log("killswitch.log"), "");
    }

    fs::create_dir(fake.path("offline")).unwrap();
    let (exit, status) = watchdog(&fake, &["status", "--json"]);
    assert_eq!(exit, Some(0));
    let status: Value = serde_json::from_str(&status).unwrap();
    assert_eq!(
        (&status["paused"], &status["stage"]),
        (&Value::Null, &json!("no_deploy"))
    );
    assert_eq!(
        watchdog(&fake, &["resume"]),
        (Some(0), "not paused\n".into())
    );
    assert_eq!(fake.log("killswitch.log"), "");
}

#[test]
fn status_shows_unknown_when_the_marker_and_state_share_an_unavailable_directory() {
    let fake = Fake::new("0.2.0");
    let config = fake.config_text("").replace(
        &fake.path("state").display().to_string(),
        &fake.path("marker").display().to_string(),
    );
    fake.load(&config);
    fs::remove_dir(fake.path("marker")).unwrap();
    fs::write(fake.path("marker"), "a regular file").unwrap();

    let (exit, status) = watchdog(&fake, &["status", "--json"]);
    assert_eq!(exit, Some(0));
    let status: Value = serde_json::from_str(&status).unwrap();
    assert_eq!(
        (&status["paused"]["by"], &status["stage"]),
        (&json!("unknown"), &json!("cant_judge"))
    );
    let detail = status["stage_detail"].as_str().unwrap();
    assert!(
        detail.contains("cannot verify pause marker directory"),
        "{detail}"
    );
    assert!(detail.contains("Watchdog state is unavailable"), "{detail}");
    assert_eq!(status["deploy_version"], Value::Null);
}

#[test]
fn resume_refuses_a_directory_suffix_on_a_marker_path() {
    let fake = Fake::new("0.2.0");
    fake.config();
    fs::write(fake.marker(), "keep the marker").unwrap();
    for suffix in ["/", "/."] {
        fs::write(
            fake.path("clock.toml"),
            format!("pause_marker = \"{}{suffix}\"\n", fake.marker().display()),
        )
        .unwrap();
        let resume = invoke(&fake, &["resume"]);
        assert_eq!(resume.status.code(), Some(1));
        assert!(String::from_utf8_lossy(&resume.stderr).contains("expected an absolute file path"));
        assert_eq!(
            fs::read_to_string(fake.marker()).unwrap(),
            "keep the marker"
        );
        assert_eq!(fake.log("killswitch.log"), "");
    }
}
