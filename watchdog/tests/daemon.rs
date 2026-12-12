mod common;

use std::fs;
use std::time::{Duration, Instant};

use common::{DAY, DEPLOYED, Fake, state};
use watchdog::daemon::step;
use watchdog::killswitch;
use watchdog::verdict::{NEEDS_APPROVAL, Outcome, Pin, SelfCheckResult, Verdict};

fn last_good_at(fake: &Fake, version: &str) {
    let config = fake.config();
    let start = DEPLOYED - 2 * DAY;
    fake.selfcheck(version, "selfcheck_pass", 0);
    fake.health(version, "health_ok", -2 * DAY);
    assert_eq!(step(&config, start).unwrap().verdict, Verdict::HealthySoFar);
    let report = step(&config, start + DAY).unwrap();
    assert_eq!(report.verdict, Verdict::Passed);
    assert!(
        report
            .log
            .contains(&format!("{version} passed its health window"))
    );
}

fn last_good_at_0_1_0(fake: &Fake) {
    last_good_at(fake, "0.1.0");
}

fn alert_events(fake: &Fake) -> Vec<String> {
    fake.log("alerts.log")
        .lines()
        .filter(|line| !line.is_empty())
        .map(|line| {
            let alert: serde_json::Value = serde_json::from_str(line).unwrap();
            alert["event"].as_str().unwrap().to_string()
        })
        .collect()
}

#[test]
fn a_clean_deploy_is_promoted_after_its_window() {
    let fake = Fake::new("0.1.0");
    last_good_at_0_1_0(&fake);
    let config = fake.config();
    fake.set_version("0.2.0");
    fake.selfcheck("0.2.0", "selfcheck_pass", 0);
    fake.health("0.2.0", "health_ok", 0);
    let first = step(&config, DEPLOYED).unwrap();
    assert_eq!(first.verdict, Verdict::HealthySoFar);
    assert_eq!(first.log, vec!["observed slimemold 0.2.0".to_string()]);
    assert_eq!(
        step(&config, DEPLOYED + DAY).unwrap().verdict,
        Verdict::Passed
    );
    assert_eq!(state(&fake).last_good.as_deref(), Some("0.2.0"));
    assert_eq!(fake.log("rollbacks.log"), "");
    assert_eq!(fake.log("alerts.log"), "");
}

#[test]
fn a_failing_self_check_rolls_back_once_and_pins() {
    let fake = Fake::new("0.1.0");
    last_good_at_0_1_0(&fake);
    let config = fake.config();
    fake.set_version("0.2.0");
    fake.selfcheck("0.2.0", "selfcheck_fail", 1);

    let report = step(&config, DEPLOYED).unwrap();
    assert!(matches!(report.verdict, Verdict::RollBack { ref to, .. } if to == "0.1.0"));
    assert_eq!(fake.log("rollbacks.log"), "install slimemold 0.1.0\n");
    assert_eq!(fake.version(), "0.1.0");
    assert_eq!(alert_events(&fake), ["rollback", "rolled_back"]);
    let status = killswitch::status(&config, DEPLOYED + 10).unwrap();
    assert_eq!(
        status
            .last_alert
            .map(|noted| (noted.alert.event.name(), noted.alert.message)),
        Some(("rolled_back".into(), "rolled back 0.2.0 to 0.1.0".into()))
    );
    let alert: serde_json::Value =
        serde_json::from_str(fake.log("alerts.log").lines().next().unwrap()).unwrap();
    assert_eq!(
        (
            &alert["schema_version"],
            &alert["version"],
            &alert["target"],
            &alert["at"]
        ),
        (
            &serde_json::json!(1),
            &serde_json::json!("0.2.0"),
            &serde_json::json!("0.1.0"),
            &serde_json::json!(DEPLOYED)
        )
    );
    assert_eq!(
        state(&fake).pin,
        Some(Pin {
            good: "0.1.0".into(),
            rejected: "0.2.0".into(),
            at: DEPLOYED
        })
    );

    fake.health("0.1.0", "health_pinned_failure", 120);
    let after = step(&config, DEPLOYED + 60).unwrap();
    assert!(after.log.contains(&"observed slimemold 0.1.0".to_string()));
    let second = step(&config, DEPLOYED + 600).unwrap();
    assert!(
        matches!(second.verdict, Verdict::PinnedFailure { ref reason } if reason.contains("no second rollback")),
        "{second:?}"
    );
    assert_eq!(fake.log("rollbacks.log"), "install slimemold 0.1.0\n");
    assert_eq!(
        alert_events(&fake),
        ["rollback", "rolled_back", "pinned_failure"]
    );
}

#[test]
fn a_failing_commit_build_alerts_without_switching_versions() {
    for good in ["0.2.0+aaaaaaaaaaaa", "0.2.0"] {
        let bad = "0.2.0+bbbbbbbbbbbb";
        let fake = Fake::new(good);
        last_good_at(&fake, good);
        let config = fake.config();
        fake.set_version(bad);
        fake.selfcheck(bad, "selfcheck_fail", 1);

        let report = step(&config, DEPLOYED).unwrap();
        assert!(
            matches!(report.verdict, Verdict::Withheld { ref to, why, .. } if to == good && why == NEEDS_APPROVAL),
            "{report:?}"
        );
        assert_eq!(
            step(&config, DEPLOYED + 60).unwrap().verdict,
            report.verdict
        );
        assert_eq!(fake.log("rollbacks.log"), "");
        assert_eq!(fake.version(), bad);
        assert_eq!(alert_events(&fake), ["rollback_withheld"]);
        assert_eq!(state(&fake).pin, None);
    }
}

#[test]
fn a_failing_release_after_a_commit_build_alerts_without_switching_versions() {
    let (good, bad) = ("0.2.0+aaaaaaaaaaaa", "0.3.0");
    let fake = Fake::new(good);
    last_good_at(&fake, good);
    let config = fake.config();
    fake.set_version(bad);
    fake.selfcheck(bad, "selfcheck_fail", 1);

    let report = step(&config, DEPLOYED).unwrap();
    assert!(matches!(report.verdict, Verdict::Withheld { ref to, .. } if to == good));
    assert_eq!(fake.log("rollbacks.log"), "");
    assert_eq!(fake.version(), bad);
}

#[test]
fn the_pin_holds_until_a_newer_release() {
    let fake = Fake::new("0.1.0");
    last_good_at_0_1_0(&fake);
    let config = fake.config();
    fake.set_version("0.2.0");
    fake.selfcheck("0.2.0", "selfcheck_fail", 1);
    step(&config, DEPLOYED).unwrap();

    fake.health("0.1.0", "health_ok", 0);
    assert_eq!(
        step(&config, DEPLOYED + 60).unwrap().verdict,
        Verdict::Pinned
    );

    fake.set_version("0.2.0");
    fake.selfcheck("0.2.0", "selfcheck_pass", 0);
    fake.health("0.2.0", "health_ok", 0);
    assert_eq!(
        step(&config, DEPLOYED + 90).unwrap().verdict,
        Verdict::Pinned
    );
    assert_eq!(fake.log("rollbacks.log"), "install slimemold 0.1.0\n");

    fake.set_version("0.2.1");
    fake.selfcheck("0.2.1", "selfcheck_pass", 0);
    fake.health("0.2.1", "health_ok", 0);
    assert_eq!(
        step(&config, DEPLOYED + 120).unwrap().verdict,
        Verdict::HealthySoFar
    );
    assert_eq!(state(&fake).pin, None);
}

#[test]
fn a_launchd_failure_seen_once_rolls_back() {
    let fake = Fake::new("0.1.0");
    last_good_at_0_1_0(&fake);
    let config = fake.config();
    fake.set_version("0.2.0");
    fake.selfcheck("0.2.0", "selfcheck_pass", 0);
    fake.health("0.2.0", "health_ok", 0);
    step(&config, DEPLOYED).unwrap();
    fake.health("0.2.0", "health_launchd_failure", 0);
    fake.health_code("0.2.0", 1);
    let report = step(&config, DEPLOYED + 3_600).unwrap();
    assert!(
        matches!(report.verdict, Verdict::RollBack { ref reason, .. } if reason.contains("clock-tick exited 78")),
        "{report:?}"
    );
    assert_eq!(fake.version(), "0.1.0");
}

#[test]
fn a_deploy_while_paused_is_checked_after_resume() {
    let fake = Fake::new("0.1.0");
    last_good_at_0_1_0(&fake);
    let config = fake.config();
    killswitch::pause(&config, "niels", None, DEPLOYED - 10).unwrap();
    fake.set_version("0.2.0");
    fake.selfcheck("0.2.0", "selfcheck_fail", 1);

    assert_eq!(
        step(&config, DEPLOYED).unwrap().verdict,
        Verdict::HealthySoFar
    );
    assert_eq!(state(&fake).deploy.unwrap().selfcheck, None);
    assert_eq!(fake.log("rollbacks.log"), "");

    killswitch::resume(&config, DEPLOYED).unwrap();
    let resumed = step(&config, DEPLOYED + 300).unwrap();
    assert!(matches!(resumed.verdict, Verdict::RollBack { .. }));
    assert_eq!(fake.log("rollbacks.log"), "install slimemold 0.1.0\n");
}

#[test]
fn a_pause_during_a_poll_withholds_its_rollback() {
    let fake = Fake::new("0.1.0");
    last_good_at_0_1_0(&fake);
    let config = fake.config();
    fake.set_version("0.2.0");
    fake.selfcheck("0.2.0", "selfcheck_pass", 0);
    fake.health("0.2.0", "health_ok", 0);
    step(&config, DEPLOYED).unwrap();
    fake.health("0.2.0", "health_launchd_failure", 0);
    let pausing = fake.write_script(
        "pausing-health",
        &format!(
            "#!/bin/sh\necho '{{\"by\":\"niels\",\"at\":{},\"reason\":null}}' > '{}'\nexec '{}' health --json\n",
            DEPLOYED + 1_500,
            fake.marker().display(),
            fake.path("slimemold").display()
        ),
    );
    let text = fake.config_text("").replace(
        &format!(
            r#"health = ["{}", "health", "--json"]"#,
            fake.path("slimemold").display()
        ),
        &format!(r#"health = ["{}"]"#, pausing.display()),
    );
    let config = fake.load(&text);

    let report = step(&config, DEPLOYED + 3_600).unwrap();
    assert!(
        matches!(report.verdict, Verdict::Withheld { ref to, .. } if to == "0.1.0"),
        "{report:?}"
    );
    assert_eq!(fake.log("rollbacks.log"), "");
    assert_eq!(alert_events(&fake), ["rollback_withheld"]);

    killswitch::resume(&config, DEPLOYED + 3_700).unwrap();
    let resumed = step(&fake.config(), DEPLOYED + 3_900).unwrap();
    assert!(
        matches!(resumed.verdict, Verdict::RollBack { ref to, .. } if to == "0.1.0"),
        "{resumed:?}"
    );
    assert_eq!(fake.log("rollbacks.log"), "install slimemold 0.1.0\n");
    assert_eq!(
        alert_events(&fake),
        ["rollback_withheld", "rollback", "rolled_back"]
    );
}

#[test]
fn a_failed_rollback_is_recorded_alerted_and_not_retried() {
    let fake = Fake::new("0.1.0");
    last_good_at_0_1_0(&fake);
    let config = fake.config();
    fake.set_version("0.2.0");
    fake.selfcheck("0.2.0", "selfcheck_fail", 1);
    fs::write(fake.path("rollback.fail"), "").unwrap();

    let report = step(&config, DEPLOYED).unwrap();
    assert!(
        report
            .log
            .iter()
            .any(|line| line.starts_with("ALERT rollback_failed")),
        "{report:?}"
    );
    assert_eq!(alert_events(&fake), ["rollback", "rollback_failed"]);
    assert!(matches!(
        state(&fake).deploy.unwrap().outcome,
        Some(Outcome::RollbackFailed { ref to, .. }) if to == "0.1.0"
    ));
    step(&config, DEPLOYED + 300).unwrap();
    assert_eq!(fake.log("rollbacks.log"), "install slimemold 0.1.0\n");
}

#[test]
fn an_unreadable_version_alerts_once_without_acting() {
    let fake = Fake::new("not-a-version");
    let config = fake.config();
    let report = step(&config, DEPLOYED).unwrap();
    assert!(
        matches!(report.verdict, Verdict::CantJudge { ref reason } if reason.starts_with("cannot read the installed version")),
        "{report:?}"
    );
    step(&config, DEPLOYED + 300).unwrap();
    assert_eq!(alert_events(&fake), ["cant_judge"]);
    assert_eq!(state(&fake).deploy, None);
    let alert: serde_json::Value =
        serde_json::from_str(fake.log("alerts.log").lines().next().unwrap()).unwrap();
    assert_eq!(alert["version"], serde_json::Value::Null);
}

#[test]
fn the_first_version_seen_has_no_rollback_target() {
    let fake = Fake::new("0.2.0");
    let config = fake.config();
    fake.selfcheck("0.2.0", "selfcheck_fail", 1);
    let report = step(&config, DEPLOYED).unwrap();
    assert!(
        matches!(report.verdict, Verdict::CantJudge { ref reason } if reason.contains("no last good version"))
    );
    assert_eq!(fake.log("rollbacks.log"), "");
}

#[test]
fn a_stuck_self_check_is_cut_off_and_counts_as_a_failure() {
    let fake = Fake::new("0.2.0");
    let slow = fake.write_script("slow", "#!/bin/sh\nexec /bin/sleep 30\n");
    let text = fake.config_text("selfcheck_deadline_secs = 1").replace(
        &format!(
            r#"selfcheck = ["{}", "selfcheck", "--json"]"#,
            fake.path("slimemold").display()
        ),
        &format!(r#"selfcheck = ["{}"]"#, slow.display()),
    );
    let config = fake.load(&text);

    let started = Instant::now();
    step(&config, DEPLOYED).unwrap();
    assert!(started.elapsed() < Duration::from_secs(10));
    let deploy = state(&fake).deploy.unwrap();
    assert!(
        matches!(deploy.selfcheck, Some(SelfCheckResult::Failed { ref reason }) if reason.contains("timed out")),
        "{deploy:?}"
    );
}

#[test]
fn an_unreadable_state_stops_the_step() {
    let fake = Fake::new("0.2.0");
    let config = fake.config();
    fs::create_dir_all(fake.path("state")).unwrap();
    fs::write(fake.path("state/state.json"), "{not json").unwrap();
    let err = step(&config, DEPLOYED).unwrap_err();
    assert!(err.contains("state.json"), "{err}");
    fs::write(
        fake.path("state/state.json"),
        r#"{"schema_version": 2, "deploy": "elsewhere"}"#,
    )
    .unwrap();
    let err = step(&config, DEPLOYED).unwrap_err();
    assert!(err.contains("state schema_version 2;"), "{err}");
}
