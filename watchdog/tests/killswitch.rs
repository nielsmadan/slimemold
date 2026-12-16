mod common;

use std::fs;

use common::{DEPLOYED, Fake};
use watchdog::contract::Pause;
use watchdog::killswitch::{self, Outcomes};
use watchdog::store::Store;
use watchdog::verdict::{Pin, State};

fn pause_record(fake: &Fake) -> serde_json::Value {
    serde_json::from_str(&fs::read_to_string(fake.marker()).unwrap()).unwrap()
}

#[test]
fn pause_writes_the_marker_records_who_and_runs_the_pause_commands() {
    let fake = Fake::new("0.2.0");
    let config = fake.config();
    let outcomes =
        killswitch::pause(&config, "niels", Some("odd deploy".into()), DEPLOYED).unwrap();
    assert_eq!(
        outcomes,
        Outcomes {
            lines: vec![
                "paused by niels at 2027-01-15T08:00:00Z".into(),
                format!("ran {} pause", fake.path("record").display()),
            ],
            failed: false,
            took_effect: true,
        }
    );
    assert_eq!(
        pause_record(&fake),
        serde_json::json!({"by": "niels", "at": DEPLOYED, "reason": "odd deploy"})
    );
    assert_eq!(fake.log("killswitch.log"), "pause\n");
    assert_eq!(
        killswitch::status(&config, DEPLOYED).unwrap().paused,
        Some(Pause {
            by: "niels".into(),
            at: DEPLOYED,
            reason: Some("odd deploy".into())
        })
    );
}

#[test]
fn pausing_again_keeps_the_first_record_and_reruns_the_commands() {
    let fake = Fake::new("0.2.0");
    let config = fake.config();
    killswitch::pause(&config, "niels", Some("first".into()), DEPLOYED).unwrap();
    let again = killswitch::pause(
        &config,
        "someone-else",
        Some("second".into()),
        DEPLOYED + 60,
    )
    .unwrap();
    assert_eq!(
        again.lines[0],
        "already paused by niels since 2027-01-15T08:00:00Z; the new reason was not recorded; pause commands run again"
    );
    assert_eq!(pause_record(&fake)["reason"], "first");
    assert_eq!(fake.log("killswitch.log"), "pause\npause\n");
}

#[test]
fn a_marker_with_fields_the_watchdog_does_not_know_is_read_as_the_pause_it_records() {
    let fake = Fake::new("0.2.0");
    let config = fake.config();
    let written = serde_json::json!({
        "by": "admin",
        "at": DEPLOYED,
        "reason": null,
        "request": "shutdown",
        "id": "5f0c1d2e3a4b5c6d7e8f9a0b1c2d3e4f",
    });
    fs::write(fake.marker(), written.to_string()).unwrap();
    assert_eq!(
        killswitch::status(&config, DEPLOYED + 60).unwrap().paused,
        Some(Pause {
            by: "admin".into(),
            at: DEPLOYED,
            reason: None
        })
    );
    let again = killswitch::pause(&config, "niels", None, DEPLOYED + 60).unwrap();
    assert_eq!(
        again.lines[0],
        "already paused by admin since 2027-01-15T08:00:00Z; pause commands run again"
    );
    assert_eq!(pause_record(&fake), written);
}

#[test]
fn pause_needs_no_readable_state() {
    let fake = Fake::new("0.2.0");
    let config = fake.config();
    fs::create_dir_all(fake.path("state")).unwrap();
    fs::write(fake.path("state/state.json"), "{not json").unwrap();
    let outcomes = killswitch::pause(&config, "niels", None, DEPLOYED).unwrap();
    assert!(!outcomes.failed, "{outcomes:?}");
    assert!(fake.marker().exists());
    assert_eq!(fake.log("killswitch.log"), "pause\n");
}

#[test]
fn a_marker_that_cannot_be_written_still_runs_the_pause_commands() {
    let fake = Fake::new("0.2.0");
    let config = fake.config();
    fs::remove_dir(fake.path("marker")).unwrap();
    let outcomes = killswitch::pause(&config, "niels", None, DEPLOYED).unwrap();
    assert_eq!((outcomes.failed, outcomes.took_effect), (true, true));
    assert!(
        outcomes.lines[0].starts_with("FAILED to write the pause marker"),
        "{outcomes:?}"
    );
    assert_eq!(fake.log("killswitch.log"), "pause\n");
}

#[test]
fn a_marker_path_that_cannot_be_checked_still_runs_the_pause_commands() {
    let fake = Fake::new("0.2.0");
    let config = fake.config();
    fs::remove_dir(fake.path("marker")).unwrap();
    fs::write(fake.path("marker"), "a file where the directory should be").unwrap();
    let outcomes = killswitch::pause(&config, "niels", None, DEPLOYED).unwrap();
    assert_eq!((outcomes.failed, outcomes.took_effect), (true, true));
    assert_eq!(fake.log("killswitch.log"), "pause\n");
    let paused = killswitch::status(&config, DEPLOYED)
        .unwrap()
        .paused
        .unwrap();
    assert!(
        paused
            .reason
            .unwrap()
            .starts_with("the pause marker cannot be checked"),
    );
}

#[test]
fn resume_removes_the_marker_and_runs_the_resume_commands() {
    let fake = Fake::new("0.2.0");
    let config = fake.config();
    killswitch::pause(&config, "niels", None, DEPLOYED).unwrap();
    let outcomes = killswitch::resume(&config, DEPLOYED).unwrap();
    assert_eq!(outcomes.lines[0], "resumed");
    assert!(!fake.marker().exists());
    assert_eq!(fake.log("killswitch.log"), "pause\nresume\n");
    assert_eq!(killswitch::status(&config, DEPLOYED).unwrap().paused, None);
}

#[test]
fn resume_lifts_a_marker_it_cannot_read() {
    let fake = Fake::new("0.2.0");
    let config = fake.config();
    fs::write(fake.marker(), "garbage").unwrap();
    assert_eq!(
        killswitch::status(&config, DEPLOYED)
            .unwrap()
            .paused
            .map(|p| p.by),
        Some("unknown".into())
    );
    assert_eq!(
        killswitch::resume(&config, DEPLOYED).unwrap().lines[0],
        "resumed"
    );
    assert!(!fake.marker().exists());
}

#[test]
fn resume_when_not_paused_does_nothing() {
    let fake = Fake::new("0.2.0");
    let config = fake.config();
    assert_eq!(
        killswitch::resume(&config, DEPLOYED).unwrap().lines,
        vec!["not paused".to_string()]
    );
    assert_eq!(fake.log("killswitch.log"), "");
}

#[test]
fn a_failing_pause_command_is_reported_but_the_pause_stands() {
    let fake = Fake::new("0.2.0");
    let text = fake.config_text("").replace(
        &format!(
            r#"pause = [["{}", "pause"]]"#,
            fake.path("record").display()
        ),
        &format!(
            r#"pause = [["{0}", "fail"], ["{0}", "pause"]]"#,
            fake.path("record").display()
        ),
    );
    let config = fake.load(&text);
    let outcomes = killswitch::pause(&config, "niels", None, DEPLOYED).unwrap();
    assert!(outcomes.failed);
    assert!(outcomes.lines[1].starts_with("FAILED "), "{outcomes:?}");
    assert_eq!(fake.log("killswitch.log"), "fail\npause\n");
    assert!(fake.marker().exists());
}

#[test]
fn clear_pin_removes_the_pin() {
    let fake = Fake::new("0.2.0");
    let config = fake.config();
    assert_eq!(killswitch::clear_pin(&config).unwrap(), "no pin set");
    let locked = Store::new(&config.state_dir).lock().unwrap();
    locked
        .save(&State {
            pin: Some(Pin {
                good: "0.1.0".into(),
                rejected: "0.2.0".into(),
                at: DEPLOYED,
            }),
            ..State::default()
        })
        .unwrap();
    drop(locked);
    assert_eq!(
        killswitch::clear_pin(&config).unwrap(),
        "cleared the pin to 0.1.0 (rejected 0.2.0)"
    );
    assert_eq!(killswitch::status(&config, DEPLOYED).unwrap().pin, None);
}

#[test]
fn status_renders_for_people_and_as_json() {
    let fake = Fake::new("0.2.0");
    let config = fake.config();
    fake.selfcheck("0.2.0", "selfcheck_pass", 0);
    fake.health("0.2.0", "health_ok", 0);
    watchdog::daemon::step(&config, DEPLOYED).unwrap();
    killswitch::pause(&config, "niels", None, DEPLOYED + 60).unwrap();
    let status = killswitch::status(&config, DEPLOYED + 120).unwrap();
    assert_eq!(
        killswitch::render(&status),
        [
            "kill switch: paused by niels since 2027-01-15T08:01:00Z",
            "version:     0.2.0",
            "stage:       in health window until 2027-01-16T08:01:00Z",
            "last alert:  none",
            "last good:   none",
            "pin:         none",
        ]
        .join("\n")
    );
    assert_eq!(
        serde_json::to_value(&status).unwrap(),
        serde_json::json!({
            "schema_version": 1,
            "paused": {"by": "niels", "at": DEPLOYED + 60, "reason": null},
            "deploy_version": "0.2.0",
            "stage": "in_window",
            "stage_detail": null,
            "window_ends_at": DEPLOYED + 86_400 + 60,
            "last_alert": null,
            "last_good": null,
            "pin": null
        })
    );
}

#[test]
fn status_escapes_control_characters() {
    let fake = Fake::new("0.2.0");
    let config = fake.config();
    killswitch::pause(&config, "x\u{1b}]52;c;\nforged", None, DEPLOYED).unwrap();
    let rendered = killswitch::render(&killswitch::status(&config, DEPLOYED).unwrap());
    assert!(
        rendered.starts_with("kill switch: paused by x\\u{1b}]52;c;\\nforged since"),
        "{rendered}"
    );
}
