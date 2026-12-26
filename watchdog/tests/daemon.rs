mod common;

use std::fs;
use std::time::{Duration, Instant};

use common::{DAY, DEPLOYED, Fake, fixture, state};
use serde_json::{Value, json};
use watchdog::daemon::{report_error, step};
use watchdog::killswitch;
use watchdog::store::Store;
use watchdog::verdict::{Outcome, Pin, SelfCheckResult, Span, Stage, Verdict};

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

fn alerts(fake: &Fake) -> Vec<Value> {
    fake.log("alerts.log")
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect()
}

fn alert_events(fake: &Fake) -> Vec<String> {
    alerts(fake)
        .iter()
        .map(|alert| alert["event"].as_str().unwrap().to_string())
        .collect()
}

fn health_report(fake: &Fake, version: &str, doc: &Value, code: i32) {
    fs::write(
        fake.path(&format!("health-{version}.json")),
        doc.to_string(),
    )
    .unwrap();
    fake.health_code(version, code);
}

fn missed_restart(agent: &str, deadline: i64) -> Value {
    json!({"agent": agent, "due_at": deadline - 36 * 60, "deadline_at": deadline})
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
fn a_failed_self_check_alerts_without_running_the_legacy_rollback_command() {
    let fake = Fake::new("0.1.0");
    last_good_at_0_1_0(&fake);
    let config = fake.config();
    fake.set_version("0.2.0");
    fake.selfcheck("0.2.0", "selfcheck_fail", 1);
    fake.health("0.2.0", "health_ok", 0);

    let report = step(&config, DEPLOYED).unwrap();
    assert!(matches!(report.verdict, Verdict::Withheld { ref to, .. } if to == "0.1.0"));
    assert_eq!(
        step(&config, DEPLOYED + 300).unwrap().verdict,
        report.verdict
    );
    assert_eq!(alert_events(&fake), ["rollback_withheld"]);
    assert_eq!(fake.version(), "0.2.0");
    assert_eq!(fake.log("rollbacks.log"), "");
    let status = killswitch::status(&config, DEPLOYED + 300).unwrap();
    assert_eq!(status.stage, Stage::RollbackWithheld);
    assert!(
        status
            .stage_detail
            .unwrap()
            .contains("operator approval required")
    );
    assert_eq!(status.pin, None);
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
}

#[test]
fn a_failing_deploy_involving_a_commit_build_leaves_the_install_unchanged() {
    for (good, bad) in [
        ("0.2.0+aaaaaaaaaaaa", "0.2.0+bbbbbbbbbbbb"),
        ("0.2.0", "0.2.0+bbbbbbbbbbbb"),
        ("0.2.0+aaaaaaaaaaaa", "0.3.0"),
    ] {
        let fake = Fake::new(good);
        last_good_at(&fake, good);
        let config = fake.config();
        fake.set_version(bad);
        fake.selfcheck(bad, "selfcheck_fail", 1);
        fake.health(bad, "health_ok", 0);

        let report = step(&config, DEPLOYED).unwrap();
        assert!(
            matches!(report.verdict, Verdict::Withheld { ref to, .. } if to == good),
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
fn a_legacy_pin_holds_until_a_newer_release() {
    let fake = Fake::new("0.1.0");
    last_good_at_0_1_0(&fake);
    let config = fake.config();
    let mut existing = state(&fake);
    existing.pin = Some(Pin {
        good: "0.1.0".into(),
        rejected: "0.2.0".into(),
        at: DEPLOYED,
    });
    Store::new(&config.state_dir)
        .lock()
        .unwrap()
        .save(&existing)
        .unwrap();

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
    assert_eq!(fake.log("rollbacks.log"), "");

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
fn a_launchd_failure_seen_once_names_the_last_good_version() {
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
        matches!(report.verdict, Verdict::Withheld { ref to, ref reason } if to == "0.1.0" && reason.contains("clock-tick exited 78")),
        "{report:?}"
    );
    assert_eq!(fake.version(), "0.2.0");
    assert_eq!(fake.log("rollbacks.log"), "");
}

#[test]
fn a_stale_job_and_overdue_restarts_alert_independently() {
    let version = "0.2.0";
    let fake = Fake::new(version);
    let config = fake.config();
    fake.selfcheck(version, "selfcheck_pass", 0);
    fake.health(version, "health_ok", 0);
    step(&config, DEPLOYED).unwrap();

    let now = DEPLOYED + 3_600;
    let first = missed_restart("first", now);
    let second = missed_restart("second", now + 60);
    let mut health: Value = serde_json::from_str(&fixture("health_unhealthy")).unwrap();
    health["generated_at"] = json!(now);
    health["restart_misses"] = json!([first]);
    health_report(&fake, version, &health, 1);
    let report = step(&config, now).unwrap();
    let first_message = format!(
        "job clock-tick is unhealthy: job-run store is 2 days behind; missed steward restarts: first due {} (recovery ended {now})",
        first["due_at"]
    );
    assert_eq!(
        report.verdict,
        Verdict::CantJudge {
            reason: first_message.clone()
        }
    );

    health["jobs"][0]["reason"] = json!("another minute behind");
    health["generated_at"] = json!(now + 60);
    health["restart_misses"] = json!([first, second]);
    health_report(&fake, version, &health, 1);
    step(&config, now + 60).unwrap();
    step(&config, now + 120).unwrap();

    assert_eq!(alert_events(&fake), ["cant_judge", "cant_judge"]);
    let messages: Vec<Value> = alerts(&fake)
        .into_iter()
        .map(|alert| alert["message"].clone())
        .collect();
    assert_eq!(
        messages,
        [
            json!(format!("{version}: {first_message}")),
            json!(format!(
                "{version}: missed steward restarts: second due {} (recovery ended {})",
                second["due_at"],
                now + 60
            )),
        ]
    );
}

fn clock_report(now: i64, last_success: i64, failed_runs: &[i64]) -> Value {
    let stopped = now - last_success > 600;
    let failed = failed_runs.last().is_some_and(|run| *run > last_success);
    let runs: Vec<Value> = failed_runs
        .iter()
        .map(|at| json!({"started_at": at, "exit": 1}))
        .collect();
    json!({
        "schema_version": 1,
        "version": "0.2.0",
        "generated_at": now,
        "jobs": [{
            "name": "clock-tick",
            "expected_interval_secs": 300,
            "last_run_at": failed_runs.last().copied().unwrap_or(last_success).max(last_success),
            "last_success_at": last_success,
            "launchd_last_exit": i32::from(failed),
            "failed_runs": runs,
            "missed_slots": [],
            "healthy": !stopped && !failed,
            "reason": if stopped { json!("no successful run") } else if failed { json!("launchd reports exit 1") } else { Value::Null },
        }]
    })
}

fn watch(fake: &Fake, now: i64, last_success: i64, failed_runs: &[i64]) -> Verdict {
    let report = clock_report(now, last_success, failed_runs);
    let code = i32::from(report["jobs"][0]["healthy"] == json!(false));
    health_report(fake, "0.2.0", &report, code);
    step(&fake.config(), now).unwrap().verdict
}

fn alert_messages(fake: &Fake) -> Vec<String> {
    alerts(fake)
        .iter()
        .map(|alert| alert["message"].as_str().unwrap().to_string())
        .collect()
}

const STOPPED: &str = "0.2.0: job clock-tick is unhealthy: no successful run";

fn passed_deploy() -> Fake {
    let fake = Fake::new("0.2.0");
    fake.selfcheck("0.2.0", "selfcheck_pass", 0);
    watch(&fake, DEPLOYED, DEPLOYED - 100, &[]);
    let end = DEPLOYED + DAY;
    assert_eq!(watch(&fake, end, end - 100, &[]), Verdict::Passed);
    fake
}

#[test]
fn a_clock_that_stops_after_the_window_alerts_once_until_it_runs_again() {
    let fake = passed_deploy();
    let stopped = DEPLOYED + 3 * DAY;
    for now in [stopped + 900, stopped + 1_200] {
        assert_eq!(watch(&fake, now, stopped, &[]), Verdict::Passed);
    }
    assert_eq!(alert_messages(&fake), [STOPPED]);
    watch(&fake, stopped + 1_500, stopped + 1_400, &[]);
    watch(&fake, stopped + 2_400, stopped + 1_400, &[]);
    assert_eq!(alert_messages(&fake), [STOPPED, STOPPED]);
    assert_eq!(state(&fake).last_good.as_deref(), Some("0.2.0"));
}

#[test]
fn a_failed_run_after_the_window_alerts() {
    let fake = passed_deploy();
    let now = DEPLOYED + 3 * DAY;
    watch(&fake, now, now - 400, &[now - 100]);
    assert_eq!(
        alert_messages(&fake),
        ["0.2.0: job clock-tick is unhealthy: launchd reports exit 1"]
    );
}

#[test]
fn an_earlier_failed_run_does_not_hide_a_clock_that_stops_in_the_window() {
    let fake = Fake::new("0.2.0");
    fake.selfcheck("0.2.0", "selfcheck_pass", 0);
    let before = [DEPLOYED - 3_600];
    watch(&fake, DEPLOYED, DEPLOYED - 100, &before);
    watch(&fake, DEPLOYED + 900, DEPLOYED, &before);
    assert_eq!(alert_messages(&fake), [STOPPED]);
}

#[test]
fn a_clock_that_goes_on_failing_does_not_alert_for_every_run() {
    let fake = Fake::new("0.2.0");
    fake.selfcheck("0.2.0", "selfcheck_pass", 0);
    watch(&fake, DEPLOYED, DEPLOYED - 100, &[]);
    let runs: Vec<i64> = (1..=20).map(|run| DEPLOYED + 300 * run).collect();
    for count in 1..=runs.len() {
        watch(&fake, runs[count - 1] + 10, DEPLOYED, &runs[..count]);
    }
    assert_eq!(
        alert_messages(&fake),
        [
            format!(
                "0.2.0: failed job runs: clock-tick exited 1 at {}; no last good version to roll back to",
                runs[0]
            ),
            STOPPED.to_string(),
        ]
    );
}

#[test]
fn a_clock_gets_time_to_run_after_a_pause() {
    let fake = passed_deploy();
    let config = fake.config();
    let paused = DEPLOYED + 3 * DAY;
    killswitch::pause(&config, "niels", None, paused).unwrap();
    watch(&fake, paused + 3_600, paused, &[]);
    killswitch::resume(&config).unwrap();
    watch(&fake, paused + 3_900, paused, &[]);
    assert_eq!(alert_messages(&fake), Vec::<String>::new());
    watch(&fake, paused + 4_600, paused, &[]);
    assert_eq!(alert_messages(&fake), [STOPPED]);
}

#[test]
fn a_clock_is_watched_whatever_the_self_check_said() {
    for (fixture_name, code) in [("selfcheck_fail", 1), ("selfcheck_unknown_schema", 0)] {
        let fake = Fake::new("0.2.0");
        fake.selfcheck("0.2.0", fixture_name, code);
        watch(&fake, DEPLOYED, DEPLOYED - 100, &[]);
        assert_eq!(alert_messages(&fake).len(), 1, "{fixture_name}");
        let failed = DEPLOYED + 300;
        watch(&fake, failed + 10, DEPLOYED, &[failed]);
        watch(&fake, failed + 300, failed + 200, &[failed]);
        let stopped = DEPLOYED + 3 * DAY;
        watch(&fake, stopped + 900, stopped, &[]);
        watch(&fake, stopped + 1_200, stopped, &[]);
        assert_eq!(
            alert_messages(&fake)[1..],
            [
                "0.2.0: job clock-tick is unhealthy: launchd reports exit 1",
                STOPPED
            ],
            "{fixture_name}"
        );
    }
}

#[test]
fn a_failed_run_after_the_window_of_a_failed_deploy_alerts() {
    let fake = Fake::new("0.2.0");
    fake.selfcheck("0.2.0", "selfcheck_pass", 0);
    let first = DEPLOYED + 300;
    watch(&fake, DEPLOYED, DEPLOYED - 100, &[]);
    watch(&fake, first + 10, DEPLOYED, &[first]);
    watch(&fake, first + 300, first + 200, &[first]);
    assert_eq!(alert_messages(&fake).len(), 1);
    let now = DEPLOYED + 3 * DAY;
    watch(&fake, now, now - 400, &[now - 100]);
    assert_eq!(
        alert_messages(&fake)[1..],
        ["0.2.0: job clock-tick is unhealthy: launchd reports exit 1"]
    );
}

#[test]
fn an_old_failed_run_does_not_hide_a_clock_that_never_succeeded() {
    let fake = Fake::new("0.2.0");
    fake.selfcheck("0.2.0", "selfcheck_pass", 0);
    for now in [DEPLOYED, DEPLOYED + 300, DEPLOYED + DAY + 300] {
        let mut report = clock_report(now, DEPLOYED - 7_200, &[DEPLOYED - 3_600]);
        report["jobs"][0]["last_success_at"] = Value::Null;
        health_report(&fake, "0.2.0", &report, 1);
        let verdict = step(&fake.config(), now).unwrap().verdict;
        assert!(matches!(verdict, Verdict::CantJudge { .. }), "{verdict:?}");
    }
    assert_eq!(alert_messages(&fake), [STOPPED]);
    assert_eq!(state(&fake).last_good, None);
}

#[test]
fn a_deploy_passes_only_once_the_clock_runs_again_after_a_pause() {
    let fake = Fake::new("0.2.0");
    fake.selfcheck("0.2.0", "selfcheck_pass", 0);
    let config = fake.config();
    let paused = DEPLOYED + DAY - 300;
    watch(&fake, DEPLOYED, DEPLOYED - 100, &[]);
    watch(&fake, paused - 100, paused - 200, &[]);
    killswitch::pause(&config, "niels", None, paused).unwrap();
    let seen = paused + 3_600;
    watch(&fake, seen, paused - 200, &[]);
    killswitch::resume(&config).unwrap();
    for now in [seen + 300, seen + 600, seen + 900] {
        assert_eq!(watch(&fake, now, paused - 200, &[]), Verdict::HealthySoFar);
    }
    watch(&fake, seen + 1_200, paused - 200, &[]);
    assert_eq!(alert_messages(&fake), [STOPPED]);
    assert_eq!(state(&fake).last_good, None);
    let verdict = watch(&fake, seen + 1_500, seen + 1_400, &[]);
    assert_eq!(verdict, Verdict::Passed);
}

fn two_jobs(fake: &Fake, now: i64, stopped: &[&str]) {
    let jobs: Vec<Value> = ["clock-tick", "clock-nudge"]
        .iter()
        .map(|name| {
            let success = if stopped.contains(name) {
                now - 900
            } else {
                now - 100
            };
            let mut job = clock_report(now, success, &[])["jobs"][0].clone();
            job["name"] = json!(name);
            job
        })
        .collect();
    let mut report = clock_report(now, now, &[]);
    report["jobs"] = json!(jobs);
    health_report(fake, "0.2.0", &report, i32::from(!stopped.is_empty()));
    step(&fake.config(), now).unwrap();
}

#[test]
fn an_undelivered_alert_keeps_no_trace_of_an_earlier_one() {
    let fake = passed_deploy();
    let sender = fs::read_to_string(fake.path("alert")).unwrap();
    let start = DEPLOYED + 3 * DAY;
    two_jobs(&fake, start, &["clock-tick"]);
    fake.write_script("alert", "#!/bin/sh\nexit 1\n");
    two_jobs(&fake, start + 300, &["clock-nudge"]);
    fake.write_script("alert", &sender);
    two_jobs(&fake, start + 600, &["clock-tick"]);
    two_jobs(&fake, start + 900, &["clock-tick"]);
    assert_eq!(alert_messages(&fake), [STOPPED, STOPPED]);
}

#[test]
fn an_undelivered_alert_does_not_repeat_a_delivered_one() {
    let fake = passed_deploy();
    let sender = fs::read_to_string(fake.path("alert")).unwrap();
    let start = DEPLOYED + 3 * DAY;
    two_jobs(&fake, start, &["clock-tick"]);
    fake.write_script("alert", "#!/bin/sh\nexit 1\n");
    two_jobs(&fake, start + 300, &["clock-tick", "clock-nudge"]);
    fake.write_script("alert", &sender);
    two_jobs(&fake, start + 600, &["clock-tick", "clock-nudge"]);
    assert_eq!(
        alert_messages(&fake),
        [
            STOPPED,
            "0.2.0: job clock-nudge is unhealthy: no successful run"
        ]
    );
}

#[test]
fn only_the_undelivered_one_of_two_alerts_is_raised_again() {
    for refused in ["failed job runs", "is unhealthy"] {
        let fake = Fake::new("0.2.0");
        fake.selfcheck("0.2.0", "selfcheck_pass", 0);
        watch(&fake, DEPLOYED, DEPLOYED - 100, &[]);
        let sender = fs::read_to_string(fake.path("alert")).unwrap();
        fake.write_script(
            "alert",
            &format!(
                "#!/bin/sh\ntext=$(cat)\ncase \"$text\" in *'{refused}'*) exit 1 ;; esac\nprintf '%s\\n' \"$text\" >> '{}'\n",
                fake.path("alerts.log").display()
            ),
        );
        let poll = |count: i64| {
            watch(
                &fake,
                DEPLOYED + 900 + 300 * count,
                DEPLOYED,
                &[DEPLOYED + 300],
            );
        };
        (0..5).for_each(poll);
        assert_eq!(alert_messages(&fake).len(), 1, "{refused}");
        fake.write_script("alert", &sender);
        (5..8).for_each(poll);
        let messages = alert_messages(&fake);
        assert_eq!(messages.len(), 2, "{refused}");
        assert!(messages[1].contains(refused), "{messages:?}");
    }
}

#[test]
fn an_error_of_the_watchdog_is_raised_until_it_is_delivered() {
    let fake = Fake::new("0.2.0");
    let config = fake.config();
    let sender = fs::read_to_string(fake.path("alert")).unwrap();
    let report = |last: Option<String>| {
        report_error(
            &config,
            last.as_deref(),
            "state.json: denied".into(),
            DEPLOYED,
        )
    };
    fake.write_script("alert", "#!/bin/sh\nexit 1\n");
    let refused = report(None);
    fake.write_script("alert", &sender);
    let delivered = report(refused);
    report(delivered);
    assert_eq!(
        alert_messages(&fake),
        ["the watchdog cannot work: state.json: denied"]
    );
}

#[test]
fn an_undelivered_alert_is_raised_again_while_it_holds() {
    for recovers in [false, true] {
        let fake = passed_deploy();
        let sender = fs::read_to_string(fake.path("alert")).unwrap();
        fake.write_script("alert", "#!/bin/sh\nexit 1\n");
        let stopped = DEPLOYED + 3 * DAY;
        watch(&fake, stopped + 900, stopped, &[]);
        fake.write_script("alert", &sender);
        let success = if recovers { stopped + 1_100 } else { stopped };
        watch(&fake, stopped + 1_200, success, &[]);
        watch(&fake, stopped + 1_500, success, &[]);
        let expected: &[&str] = if recovers { &[] } else { &[STOPPED] };
        assert_eq!(alert_messages(&fake), expected);
    }
}

#[test]
fn late_health_diagnostics_do_not_erase_or_repeat_a_withheld_rollback() {
    let version = "0.2.0";
    let fake = Fake::new("0.1.0");
    last_good_at_0_1_0(&fake);
    let config = fake.config();
    fake.set_version(version);
    fake.selfcheck(version, "selfcheck_pass", 0);
    fake.health(version, "health_ok", 0);
    step(&config, DEPLOYED).unwrap();
    fake.health(version, "health_launchd_failure", 0);
    fake.health_code(version, 1);
    let now = DEPLOYED + 3_600;
    let withheld = step(&config, now).unwrap().verdict;
    assert!(matches!(withheld, Verdict::Withheld { .. }));
    let marked = state(&fake).deploy.unwrap();

    let mut health: Value = serde_json::from_str(&fixture("health_ok")).unwrap();
    let restart = missed_restart("sample", now + 60);
    health["generated_at"] = json!(now + 60);
    health["restart_misses"] = json!([restart]);
    health_report(&fake, version, &health, 0);
    assert_eq!(step(&config, now + 60).unwrap().verdict, withheld);

    let mut broken = json!({
        "schema_version": 1,
        "version": version,
        "generated_at": now + 120,
        "status": "error",
        "error": {"code": "store_unreadable", "message": "fixture store inaccessible"}
    });
    health_report(&fake, version, &broken, 2);
    assert_eq!(step(&config, now + 120).unwrap().verdict, withheld);
    broken["error"]["message"] = json!("fixture store still inaccessible");
    health_report(&fake, version, &broken, 2);
    assert_eq!(step(&config, now + 180).unwrap().verdict, withheld);
    health_report(&fake, version, &health, 0);
    assert_eq!(step(&config, now + 240).unwrap().verdict, withheld);

    assert_eq!(
        alert_events(&fake),
        ["rollback_withheld", "cant_judge", "cant_judge"]
    );
    let sent = alerts(&fake);
    assert_eq!(
        (&sent[1]["message"], &sent[2]["message"]),
        (
            &json!(format!(
                "{version}: missed steward restarts: sample due {} (recovery ended {})",
                restart["due_at"],
                now + 60
            )),
            &json!(format!(
                "{version}: health: store_unreadable: fixture store inaccessible"
            )),
        )
    );
    let final_state = state(&fake);
    let deploy = final_state.deploy.unwrap();
    assert_eq!(
        (deploy.failures, deploy.missed),
        (marked.failures, marked.missed)
    );
    assert_eq!((deploy.outcome, final_state.pin), (None, None));
    assert_eq!(fake.version(), version);
    assert_eq!(fake.log("rollbacks.log"), "");
}

#[test]
fn a_deploy_while_paused_is_checked_after_resume() {
    let fake = Fake::new("0.1.0");
    last_good_at_0_1_0(&fake);
    let config = fake.config();
    killswitch::pause(&config, "niels", None, DEPLOYED - 10).unwrap();
    fake.set_version("0.2.0");
    fake.selfcheck("0.2.0", "selfcheck_fail", 1);
    fake.health("0.2.0", "health_ok", 0);

    assert_eq!(
        step(&config, DEPLOYED).unwrap().verdict,
        Verdict::HealthySoFar
    );
    assert_eq!(state(&fake).deploy.unwrap().selfcheck, None);
    assert_eq!(fake.log("rollbacks.log"), "");

    killswitch::resume(&config).unwrap();
    let resumed = step(&config, DEPLOYED + 300).unwrap();
    assert!(matches!(resumed.verdict, Verdict::Withheld { .. }));
    assert_eq!(alert_events(&fake), ["rollback_withheld"]);
    assert_eq!(fake.log("rollbacks.log"), "");
}

#[test]
fn an_unavailable_marker_directory_preserves_a_pause_until_a_verified_observation() {
    for restore_marker in [false, true] {
        let fake = Fake::new("0.2.0");
        let mut config = fake.config();
        let marker_dir = fake.path("marker");
        let moved_dir = fake.path("offline");
        let state_path = config.state_dir.join("state.json");
        let previous = json!({
            "schema_version": 1,
            "deploy": {"version": "0.2.0", "detected_at": DEPLOYED},
            "pauses": [{"start": DEPLOYED + 10, "seen": DEPLOYED + 20, "end": null}]
        })
        .to_string();
        fs::create_dir(&config.state_dir).unwrap();
        fs::write(&state_path, &previous).unwrap();
        killswitch::pause(&config, "operator", None, DEPLOYED + 10).unwrap();
        fs::rename(&marker_dir, &moved_dir).unwrap();

        let version = fake.write_script(
            "tracked-version",
            "#!/bin/sh\necho version >> \"$(dirname \"$0\")/probes.log\"\necho 'slimemold 0.2.0'\n",
        );
        config.commands.version = vec![version.display().to_string()];
        for now in [DEPLOYED + 30, DEPLOYED + 40] {
            let error = step(&config, now).unwrap_err();
            assert!(
                error.starts_with("cannot verify pause marker directory"),
                "{error}"
            );
        }
        let unknown = killswitch::status(&config, DEPLOYED + 40).unwrap();
        assert_eq!(
            (
                unknown.stage,
                unknown.deploy_version.as_deref(),
                unknown.window_ends_at
            ),
            (Stage::CantJudge, Some("0.2.0"), None)
        );
        assert_eq!(fs::read_to_string(&state_path).unwrap(), previous);
        assert_eq!(fake.log("probes.log"), "");
        assert_eq!(alert_events(&fake), Vec::<String>::new());
        assert_eq!(fake.log("rollbacks.log"), "");

        if !restore_marker {
            fs::remove_file(moved_dir.join("paused")).unwrap();
        }
        fs::rename(&moved_dir, &marker_dir).unwrap();
        fake.selfcheck("0.2.0", "selfcheck_pass", 0);
        fake.health("0.2.0", "health_ok", 0);

        let restored_at = DEPLOYED + 50;
        assert_eq!(
            step(&config, restored_at).unwrap().verdict,
            Verdict::HealthySoFar
        );
        let state = state(&fake);
        let (seen, end) = if restore_marker {
            (restored_at, None)
        } else {
            (DEPLOYED + 20, Some(DEPLOYED + 20))
        };
        assert_eq!(
            state.pauses,
            [Span {
                start: DEPLOYED + 10,
                seen,
                end
            }]
        );
        let deploy = state.deploy.unwrap();
        assert_eq!(
            deploy.selfcheck,
            (!restore_marker).then_some(SelfCheckResult::Passed)
        );
        assert_eq!(fake.log("probes.log"), "version\n");
    }
}

#[test]
fn losing_the_marker_directory_during_a_probe_discards_the_sample() {
    let fake = Fake::new("0.1.0");
    last_good_at_0_1_0(&fake);
    let mut config = fake.config();
    fake.set_version("0.2.0");
    fake.selfcheck("0.2.0", "selfcheck_pass", 0);
    fake.health("0.2.0", "health_ok", 0);
    step(&config, DEPLOYED).unwrap();
    fake.health("0.2.0", "health_launchd_failure", 0);
    fake.health_code("0.2.0", 1);
    let offline = fake.write_script(
        "losing-health",
        "#!/bin/sh\ncd \"$(dirname \"$0\")\" || exit 1\nmv marker offline && exec ./slimemold health --json\n",
    );
    let health = config.commands.health.clone();
    config.commands.health = vec![offline.display().to_string()];
    let before = fs::read(config.state_dir.join("state.json")).unwrap();

    let error = step(&config, DEPLOYED + 3_600).unwrap_err();
    assert!(
        error.starts_with("cannot verify pause marker directory"),
        "{error}"
    );
    assert!(fake.path("offline").is_dir());
    assert_eq!(
        fs::read(config.state_dir.join("state.json")).unwrap(),
        before
    );
    assert_eq!(alert_events(&fake), Vec::<String>::new());
    assert_eq!(fake.log("rollbacks.log"), "");

    fs::rename(fake.path("offline"), fake.path("marker")).unwrap();
    config.commands.health = health;
    let resumed = step(&config, DEPLOYED + 3_610).unwrap();
    assert!(matches!(resumed.verdict, Verdict::Withheld { ref to, .. } if to == "0.1.0"));
    assert_eq!(alert_events(&fake), ["rollback_withheld"]);
    assert_eq!(fake.log("rollbacks.log"), "");
}

#[test]
fn losing_the_marker_directory_during_a_failed_version_probe_holds_its_alert() {
    let fake = Fake::new("0.1.0");
    last_good_at_0_1_0(&fake);
    let mut config = fake.config();
    let offline = fake.write_script(
        "losing-version",
        "#!/bin/sh\ncd \"$(dirname \"$0\")\" || exit 1\nmv marker offline\nexit 1\n",
    );
    config.commands.version = vec![offline.display().to_string()];
    let state_path = config.state_dir.join("state.json");
    let before = fs::read(&state_path).unwrap();

    let error = step(&config, DEPLOYED).unwrap_err();
    assert!(
        error.starts_with("cannot verify pause marker directory"),
        "{error}"
    );
    assert!(fake.path("offline").is_dir());
    assert_eq!(fs::read(state_path).unwrap(), before);
    assert_eq!(alert_events(&fake), Vec::<String>::new());
    assert_eq!(fake.log("rollbacks.log"), "");
}

#[test]
fn a_marker_seen_during_a_failed_version_probe_is_recorded() {
    let fake = Fake::new("0.1.0");
    let mut config = fake.config();
    let pausing = fake.write_script(
        "pausing-version",
        &format!(
            "#!/bin/sh\ncd \"$(dirname \"$0\")\" || exit 1\necho '{{\"by\":\"operator\",\"at\":{DEPLOYED},\"reason\":null}}' > marker/paused\nexit 1\n"
        ),
    );
    config.commands.version = vec![pausing.display().to_string()];

    assert!(matches!(
        step(&config, DEPLOYED + 10).unwrap().verdict,
        Verdict::CantJudge { .. }
    ));
    assert_eq!(
        state(&fake).pauses,
        [Span {
            start: DEPLOYED,
            seen: DEPLOYED + 10,
            end: None
        }]
    );
    assert_eq!(alert_events(&fake), ["cant_judge"]);
}

#[test]
fn a_pause_during_a_poll_does_not_change_the_manual_rollback_requirement() {
    let fake = Fake::new("0.1.0");
    last_good_at_0_1_0(&fake);
    let config = fake.config();
    fake.set_version("0.2.0");
    fake.selfcheck("0.2.0", "selfcheck_pass", 0);
    fake.health("0.2.0", "health_ok", 0);
    step(&config, DEPLOYED).unwrap();
    let mut health: Value = serde_json::from_str(&fixture("health_launchd_failure")).unwrap();
    let deadline = DEPLOYED + 1_800;
    health["generated_at"] = json!(deadline + 30);
    health["restart_misses"] = json!([missed_restart("while-paused", deadline)]);
    health_report(&fake, "0.2.0", &health, 1);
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

    killswitch::resume(&config).unwrap();
    let resumed = step(&fake.config(), DEPLOYED + 3_900).unwrap();
    assert_eq!(resumed.verdict, report.verdict);
    assert_eq!(alert_events(&fake), ["rollback_withheld"]);
    assert_eq!(fake.log("rollbacks.log"), "");
    assert_eq!(fake.version(), "0.2.0");
}

#[test]
fn an_interrupted_legacy_rollback_is_reported_once_and_never_resumed() {
    let fake = Fake::new("0.2.0");
    let config = fake.config();
    let legacy = serde_json::json!({
        "schema_version": 1,
        "last_good": "0.1.0",
        "pin": {"good": "0.1.0", "rejected": "0.2.0", "at": DEPLOYED},
        "deploy": {
            "version": "0.2.0",
            "detected_at": DEPLOYED - 60,
            "outcome": {"outcome": "rolling_back", "to": "0.1.0", "at": DEPLOYED}
        }
    });
    fs::create_dir_all(&config.state_dir).unwrap();
    fs::write(config.state_dir.join("state.json"), legacy.to_string()).unwrap();

    assert_eq!(
        step(&config, DEPLOYED + 60).unwrap().verdict,
        Verdict::AfterRollback
    );
    step(&config, DEPLOYED + 300).unwrap();
    assert_eq!(alert_events(&fake), ["rollback_failed"]);
    assert!(matches!(
        state(&fake).deploy.unwrap().outcome,
        Some(Outcome::RollbackFailed { ref to, .. }) if to == "0.1.0"
    ));
    assert_eq!(fake.log("rollbacks.log"), "");
    assert_eq!(fake.version(), "0.2.0");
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
