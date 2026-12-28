mod common;

use common::{DAY, DEPLOYED, fixture};
use watchdog::contract::Pause;
use watchdog::verdict::{
    Action, Alert, AlertEvent, Deploy, HealthResult, Outcome, Pin, Progress, RECORD_LIMIT,
    SelfCheckResult, Span, Stage, State, Verdict, Window, decide, observe_pause, observe_version,
    progress, read_health, read_selfcheck, record_health, record_selfcheck, recover, settle,
    unreadable_version,
};

const HOUR: i64 = 3_600;

const WINDOW: Window = Window {
    window_secs: 86_400,
    failed_runs_for_rollback: 1,
    missed_slots_for_rollback: 1,
};

fn selfcheck(name: &str, version: &str) -> SelfCheckResult {
    let code = i32::from(name == "selfcheck_fail");
    read_selfcheck(Some(code), &fixture(name), version)
}

fn doc(version: &str, last_run_at: i64, exit: i64, missed: &[i64]) -> String {
    serde_json::json!({
        "schema_version": 1,
        "version": version,
        "generated_at": last_run_at,
        "jobs": [{
            "name": "clock-tick",
            "last_run_at": last_run_at,
            "launchd_last_exit": exit,
            "missed_slots": missed,
            "healthy": true
        }]
    })
    .to_string()
}

fn observed(version: &str) -> State {
    State {
        last_good: Some("0.1.0".into()),
        ..observe_version(&State::default(), version, DEPLOYED)
    }
}

fn fold(state: &State, window: &Window, docs: &[String]) -> State {
    docs.iter()
        .zip(1..)
        .fold(state.clone(), |state, (text, i)| {
            record_health(
                &state,
                &read_health(Some(0), text),
                window,
                DEPLOYED + 600 * i,
            )
        })
}

fn passing_with(window: &Window, docs: &[String]) -> State {
    fold(
        &record_selfcheck(&observed("0.2.0"), SelfCheckResult::Passed),
        window,
        docs,
    )
}

fn fixtures(names: &[&str]) -> Vec<String> {
    names.iter().map(|name| fixture(name)).collect()
}

fn passing(names: &[&str]) -> State {
    passing_with(&WINDOW, &fixtures(names))
}

fn pinned(version: &str, names: &[&str]) -> State {
    let state = State {
        pin: Some(Pin {
            good: "0.1.0".into(),
            rejected: "0.2.0".into(),
            at: DEPLOYED - HOUR,
        }),
        ..record_selfcheck(&observed(version), SelfCheckResult::Passed)
    };
    fold(&state, &WINDOW, &fixtures(names))
}

fn paused(state: &State, start: i64, end: Option<i64>) -> State {
    State {
        pauses: vec![Span {
            start,
            seen: end.unwrap_or(start),
            end,
        }],
        ..state.clone()
    }
}

fn withheld_to(to: &str) -> impl Fn(&Verdict) -> bool + '_ {
    move |verdict| matches!(verdict, Verdict::Withheld { to: target, .. } if target == to)
}

fn with_outcome(mut state: State, outcome: Outcome) -> State {
    state.deploy.as_mut().unwrap().outcome = Some(outcome);
    state
}

fn cant_judge_containing(text: &str) -> impl Fn(&Verdict) -> bool + '_ {
    move |verdict| matches!(verdict, Verdict::CantJudge { reason } if reason.contains(text))
}

fn events(actions: &[Action]) -> Vec<AlertEvent> {
    actions
        .iter()
        .filter_map(|action| match action {
            Action::Alert(Alert { event, .. })
            | Action::HealthAlert {
                alert: Alert { event, .. },
                ..
            } => Some(*event),
            Action::Info { .. } => None,
        })
        .collect()
}

#[test]
fn healthy_so_far_while_waiting_for_the_self_check() {
    assert_eq!(
        decide(&observed("0.2.0"), &WINDOW, DEPLOYED + 60),
        Verdict::HealthySoFar
    );
}

#[test]
fn a_failed_self_check_names_the_last_good_version_for_review() {
    let state = record_selfcheck(&observed("0.2.0"), selfcheck("selfcheck_fail", "0.2.0"));
    assert_eq!(
        decide(&state, &WINDOW, DEPLOYED + 60),
        Verdict::Withheld {
            to: "0.1.0".into(),
            reason: "self-check failed: store_opens: database disk image is malformed".into()
        }
    );
}

#[test]
fn an_unknown_self_check_schema_cannot_be_judged() {
    let state = record_selfcheck(
        &observed("0.2.0"),
        selfcheck("selfcheck_unknown_schema", "0.2.0"),
    );
    let verdict = decide(&state, &WINDOW, DEPLOYED + 60);
    assert!(
        cant_judge_containing("unknown schema_version 2")(&verdict),
        "{verdict:?}"
    );
}

#[test]
fn healthy_so_far_inside_the_window() {
    assert_eq!(
        decide(&passing(&["health_ok"]), &WINDOW, DEPLOYED + HOUR),
        Verdict::HealthySoFar
    );
}

#[test]
fn passes_once_the_window_ends_cleanly_and_promotes_the_version() {
    let state = passing(&["health_ok", "health_ok"]);
    let verdict = decide(&state, &WINDOW, DEPLOYED + DAY);
    assert_eq!(verdict, Verdict::Passed);
    let (settled, actions) = settle(&state, &verdict, DEPLOYED + DAY);
    assert_eq!(settled.last_good.as_deref(), Some("0.2.0"));
    assert_eq!(
        settled.deploy.as_ref().unwrap().outcome,
        Some(Outcome::Passed { at: DEPLOYED + DAY })
    );
    assert_eq!(
        actions,
        vec![Action::Info {
            message: "0.2.0 passed its health window".into()
        }]
    );
    assert_eq!(settle(&settled, &verdict, DEPLOYED + DAY + 300).1, vec![]);
}

#[test]
fn a_launchd_job_failure_in_the_window_alerts_without_pinning() {
    let state = passing(&["health_ok", "health_launchd_failure"]);
    let verdict = decide(&state, &WINDOW, DEPLOYED + 2 * HOUR);
    assert_eq!(
        verdict,
        Verdict::Withheld {
            to: "0.1.0".into(),
            reason: "failed job runs: clock-tick exited 78 at 1800001200".into()
        }
    );
    let (settled, actions) = settle(&state, &verdict, DEPLOYED + 2 * HOUR);
    assert_eq!((settled.pin, settled.deploy), (None, state.deploy));
    assert_eq!(
        actions,
        vec![Action::Alert(Alert {
            event: AlertEvent::RollbackWithheld,
            version: Some("0.2.0".into()),
            target: Some("0.1.0".into()),
            message: "0.2.0: failed job runs: clock-tick exited 78 at 1800001200; rollback to 0.1.0 withheld: diagnose and repair first; operator approval required".into(),
        })]
    );
}

#[test]
fn a_failure_gone_by_the_next_poll_still_alerts() {
    let state = passing(&["health_launchd_failure", "health_ok"]);
    let verdict = decide(&state, &WINDOW, DEPLOYED + 2 * HOUR);
    assert!(withheld_to("0.1.0")(&verdict), "{verdict:?}");
}

#[test]
fn a_failed_run_slimemold_recorded_between_polls_still_alerts() {
    let text = doc("0.2.0", DEPLOYED + 1_200, 0, &[]).replace(
        "\"healthy\":true",
        "\"healthy\":true,\"failed_runs\":[{\"started_at\":1800000900,\"exit\":1}]",
    );
    let verdict = decide(&passing_with(&WINDOW, &[text]), &WINDOW, DEPLOYED + HOUR);
    assert_eq!(
        verdict,
        Verdict::Withheld {
            to: "0.1.0".into(),
            reason: "failed job runs: clock-tick exited 1 at 1800000900".into()
        }
    );
}

#[test]
fn health_exiting_1_is_still_a_result() {
    let result = read_health(Some(1), &fixture("health_launchd_failure"));
    assert!(
        matches!(result, HealthResult::Snapshot { .. }),
        "{result:?}"
    );
    let state = record_health(
        &record_selfcheck(&observed("0.2.0"), SelfCheckResult::Passed),
        &result,
        &WINDOW,
        DEPLOYED + HOUR,
    );
    assert!(withheld_to("0.1.0")(&decide(
        &state,
        &WINDOW,
        DEPLOYED + HOUR
    )));
}

#[test]
fn a_missed_slot_in_the_window_alerts() {
    let verdict = decide(&passing(&["health_missed_slot"]), &WINDOW, DEPLOYED + HOUR);
    assert_eq!(
        verdict,
        Verdict::Withheld {
            to: "0.1.0".into(),
            reason: "missed scheduler slots: clock-tick due 1800001500".into()
        }
    );
}

#[test]
fn failures_from_before_the_deploy_do_not_count() {
    assert_eq!(
        decide(
            &passing(&["health_failures_before_deploy"]),
            &WINDOW,
            DEPLOYED + HOUR
        ),
        Verdict::HealthySoFar
    );
}

#[test]
fn a_failure_at_the_last_second_of_the_window_counts() {
    let end = DEPLOYED + DAY;
    let at_end = passing_with(&WINDOW, &[doc("0.2.0", end, 1, &[])]);
    assert!(withheld_to("0.1.0")(&decide(&at_end, &WINDOW, end)));
    let after = passing_with(&WINDOW, &[doc("0.2.0", end + 1, 1, &[])]);
    assert_eq!(decide(&after, &WINDOW, end + 1), Verdict::Passed);
}

#[test]
fn a_slot_due_at_the_last_second_of_the_window_counts() {
    let end = DEPLOYED + DAY;
    let at_end = passing_with(&WINDOW, &[doc("0.2.0", end, 0, &[end])]);
    assert!(withheld_to("0.1.0")(&decide(&at_end, &WINDOW, end)));
    let after = passing_with(&WINDOW, &[doc("0.2.0", end + 1, 0, &[end + 1])]);
    assert_eq!(decide(&after, &WINDOW, end + 1), Verdict::Passed);
}

#[test]
fn one_run_reported_by_launchd_and_slimemold_counts_once() {
    let window = Window {
        failed_runs_for_rollback: 2,
        ..WINDOW
    };
    let text = doc("0.2.0", DEPLOYED + 900, 143, &[]).replace(
        "\"healthy\":true",
        "\"healthy\":true,\"failed_runs\":[{\"started_at\":1800000900,\"exit\":1}]",
    );
    let state = passing_with(&window, &[text]);
    assert_eq!(state.deploy.as_ref().unwrap().failures.len(), 1);
    assert_eq!(
        decide(&state, &window, DEPLOYED + HOUR),
        Verdict::HealthySoFar
    );
}

#[test]
fn an_unhealthy_job_explained_by_a_failure_below_the_threshold_is_not_a_mystery() {
    let window = Window {
        failed_runs_for_rollback: 2,
        ..WINDOW
    };
    let text = doc("0.2.0", DEPLOYED + 900, 1, &[]).replace(
        "\"healthy\":true",
        "\"healthy\":false,\"reason\":\"last run exited 1\"",
    );
    assert_eq!(
        decide(&passing_with(&window, &[text]), &window, DEPLOYED + HOUR),
        Verdict::HealthySoFar
    );
}

#[test]
fn the_failure_threshold_counts_distinct_runs() {
    let window = Window {
        failed_runs_for_rollback: 2,
        ..WINDOW
    };
    let once = doc("0.2.0", DEPLOYED + 600, 1, &[]);
    let repeated = passing_with(&window, &[once.clone(), once.clone()]);
    assert_eq!(
        decide(&repeated, &window, DEPLOYED + HOUR),
        Verdict::HealthySoFar
    );
    let twice = passing_with(&window, &[once, doc("0.2.0", DEPLOYED + 900, 1, &[])]);
    assert!(withheld_to("0.1.0")(&decide(
        &twice,
        &window,
        DEPLOYED + HOUR
    )));
}

#[test]
fn the_missed_slot_threshold_counts_distinct_slots() {
    let window = Window {
        missed_slots_for_rollback: 2,
        ..WINDOW
    };
    let one = doc("0.2.0", DEPLOYED + 900, 0, &[DEPLOYED + 600]);
    let same = passing_with(&window, &[one.clone(), one.clone()]);
    assert_eq!(
        decide(&same, &window, DEPLOYED + HOUR),
        Verdict::HealthySoFar
    );
    let two = passing_with(
        &window,
        &[one, doc("0.2.0", DEPLOYED + 1_500, 0, &[DEPLOYED + 1_200])],
    );
    assert!(withheld_to("0.1.0")(&decide(
        &two,
        &window,
        DEPLOYED + HOUR
    )));
}

#[test]
fn an_unhealthy_job_alerts_once_and_again_after_it_recovers() {
    let state = passing(&["health_unhealthy"]);
    let verdict = decide(&state, &WINDOW, DEPLOYED + HOUR);
    assert_eq!(
        verdict,
        Verdict::CantJudge {
            reason: "job clock-tick is unhealthy: job-run store is 2 days behind".into()
        }
    );
    let (alerted, actions) = settle(&state, &verdict, DEPLOYED + HOUR);
    assert_eq!(events(&actions), vec![AlertEvent::CantJudge]);
    assert_eq!(settle(&alerted, &verdict, DEPLOYED + HOUR + 300).1, vec![]);
    let good = record_health(
        &alerted,
        &read_health(Some(0), &fixture("health_ok")),
        &WINDOW,
        DEPLOYED + HOUR + 600,
    );
    let (recovered, _) = settle(&good, &Verdict::HealthySoFar, DEPLOYED + HOUR + 600);
    assert_eq!(
        recovered.last_alert.as_ref().map(|noted| noted.at),
        Some(DEPLOYED + HOUR)
    );
    let unhealthy_again = record_health(
        &recovered,
        &read_health(Some(1), &fixture("health_unhealthy")),
        &WINDOW,
        DEPLOYED + HOUR + 900,
    );
    assert_eq!(
        events(&settle(&unhealthy_again, &verdict, DEPLOYED + HOUR + 900).1),
        vec![AlertEvent::CantJudge]
    );
}

#[test]
fn an_unknown_health_schema_cannot_be_judged_and_never_rolls_back() {
    let state = passing(&["health_ok", "health_unknown_schema"]);
    let verdict = decide(&state, &WINDOW, DEPLOYED + DAY);
    assert!(
        cant_judge_containing("health: unknown schema_version 2")(&verdict),
        "{verdict:?}"
    );
}

#[test]
fn health_from_another_version_cannot_be_judged() {
    let verdict = decide(
        &passing(&["health_other_version"]),
        &WINDOW,
        DEPLOYED + HOUR,
    );
    assert!(
        cant_judge_containing("health reports version 0.1.0, deployed 0.2.0")(&verdict),
        "{verdict:?}"
    );
}

#[test]
fn health_listing_no_jobs_cannot_pass() {
    let empty = format!(
        r#"{{"schema_version": 1, "version": "0.2.0", "generated_at": {DEPLOYED}, "jobs": []}}"#
    );
    let verdict = decide(&passing_with(&WINDOW, &[empty]), &WINDOW, DEPLOYED + DAY);
    assert_eq!(
        verdict,
        Verdict::CantJudge {
            reason: "health lists no jobs".into()
        }
    );
}

#[test]
fn a_health_error_document_cannot_pass_and_reports_the_error_message() {
    let output = serde_json::json!({
        "schema_version": 1,
        "version": "0.2.0",
        "generated_at": DEPLOYED + HOUR,
        "status": "error",
        "warnings": [],
        "error": {"code": "store_unreadable", "message": "database is locked"}
    })
    .to_string();
    let state = record_health(
        &passing(&["health_ok"]),
        &read_health(Some(2), &output),
        &WINDOW,
        DEPLOYED + HOUR,
    );
    let verdict = decide(&state, &WINDOW, DEPLOYED + DAY);
    assert_eq!(
        verdict,
        Verdict::CantJudge {
            reason: "health: store_unreadable: database is locked".into()
        }
    );
    let (_, actions) = settle(&state, &verdict, DEPLOYED + DAY);
    assert_eq!(events(&actions), [AlertEvent::CantJudge]);
}

fn with_restart_miss(due_at: i64, deadline_at: i64) -> HealthResult {
    let mut health: serde_json::Value = serde_json::from_str(&fixture("health_ok")).unwrap();
    health["generated_at"] = deadline_at.into();
    health["restart_misses"] = serde_json::json!([{
        "agent": "sample",
        "due_at": due_at,
        "deadline_at": deadline_at
    }]);
    read_health(Some(0), &health.to_string())
}

#[test]
fn a_stewards_missed_restart_alerts_without_becoming_a_deploy_failure() {
    let now = DEPLOYED + HOUR;
    let due = now - 36 * 60;
    let state = passing(&["health_ok"]);
    let result = record_health(&state, &with_restart_miss(due, now), &WINDOW, now);
    let deploy = result.deploy.as_ref().unwrap();
    let baseline = state.deploy.as_ref().unwrap();
    assert_eq!(
        (&deploy.failures, &deploy.missed),
        (&baseline.failures, &baseline.missed)
    );
    let verdict = decide(&result, &WINDOW, now);
    assert_eq!(
        verdict,
        Verdict::CantJudge {
            reason: format!("missed steward restarts: sample due {due} (recovery ended {now})")
        }
    );
    let (settled, actions) = settle(&result, &verdict, now);
    assert_eq!(
        actions,
        [Action::HealthAlert {
            alert: Alert {
                event: AlertEvent::CantJudge,
                version: Some("0.2.0".into()),
                target: None,
                message: format!(
                    "0.2.0: missed steward restarts: sample due {due} (recovery ended {now})"
                ),
            },
            keys: settled.deploy.clone().unwrap().health_alert_keys,
        }]
    );
    assert_eq!(settle(&settled, &verdict, now + 1).1, vec![]);

    let recovered = record_health(
        &settled,
        &read_health(Some(0), &fixture("health_ok")),
        &WINDOW,
        now + 300,
    );
    assert_eq!(
        decide(&recovered, &WINDOW, now + 300),
        Verdict::HealthySoFar
    );
}

#[test]
fn a_restart_whose_recovery_deadline_fell_during_a_confirmed_pause_is_not_a_miss() {
    let deadline = DEPLOYED + HOUR;
    let now = deadline + 90;
    let state = paused(&passing(&["health_ok"]), deadline - 30, Some(deadline + 30));
    let result = record_health(
        &state,
        &with_restart_miss(deadline - 36 * 60, deadline),
        &WINDOW,
        now,
    );
    assert_eq!(decide(&result, &WINDOW, now), Verdict::HealthySoFar);
}

#[test]
fn unobserved_slots_and_the_latest_hold_are_not_misses_or_failures() {
    let mut health: serde_json::Value = serde_json::from_str(&fixture("health_ok")).unwrap();
    health["status"] = "ok".into();
    health["warnings"] = serde_json::json!(["launchd evidence unavailable"]);
    health["latest_pause"] = serde_json::json!({
        "at": DEPLOYED + 300,
        "job": "clock-tick",
        "decision": "unavailable",
        "reason": "cannot check pause marker"
    });
    health["jobs"][0]["unobserved_slots"] = serde_json::json!([DEPLOYED + 600]);

    let state = passing_with(&WINDOW, &[health.to_string()]);
    assert_eq!(decide(&state, &WINDOW, DEPLOYED + DAY), Verdict::Passed);
}

#[test]
fn incompatible_health_status_and_exit_are_not_a_successful_snapshot() {
    let healthy = fixture("health_ok");
    assert!(
        matches!(read_health(Some(2), &healthy), HealthResult::CantJudge { reason }
            if reason.starts_with("no health error document:"))
    );
    let mut invalid: serde_json::Value = serde_json::from_str(&healthy).unwrap();
    invalid["status"] = "error".into();
    assert_eq!(
        read_health(Some(0), &invalid.to_string()),
        HealthResult::CantJudge {
            reason: "health status error requires exit 2".into()
        }
    );
    assert_eq!(
        read_health(Some(3), &healthy),
        HealthResult::CantJudge {
            reason: "unexpected exit 3".into()
        }
    );
}

#[test]
fn a_failure_without_a_last_good_version_alerts() {
    let state = State {
        last_good: None,
        ..passing(&["health_launchd_failure"])
    };
    let verdict = decide(&state, &WINDOW, DEPLOYED + HOUR);
    assert!(
        cant_judge_containing("no last good version to roll back to")(&verdict),
        "{verdict:?}"
    );
}

#[test]
fn a_failure_still_names_the_last_good_version_while_paused() {
    let state = paused(
        &passing(&["health_launchd_failure"]),
        DEPLOYED + 1_500,
        None,
    );
    let verdict = decide(&state, &WINDOW, DEPLOYED + HOUR);
    assert!(withheld_to("0.1.0")(&verdict), "{verdict:?}");
    let (_, actions) = settle(&state, &verdict, DEPLOYED + HOUR);
    assert_eq!(events(&actions), vec![AlertEvent::RollbackWithheld]);
}

#[test]
fn a_pause_does_not_count_its_missed_slots_and_extends_the_window() {
    let missed = doc("0.2.0", DEPLOYED + 1_200, 0, &[DEPLOYED + 1_500]);
    let state = paused(
        &passing_with(&WINDOW, &[missed]),
        DEPLOYED + 1_000,
        Some(DEPLOYED + 2_000),
    );
    assert_eq!(
        decide(&state, &WINDOW, DEPLOYED + DAY),
        Verdict::HealthySoFar
    );
    assert_eq!(
        decide(&state, &WINDOW, DEPLOYED + DAY + 1_000),
        Verdict::Passed
    );
}

#[test]
fn no_version_passes_while_paused() {
    let state = paused(&passing(&["health_ok"]), DEPLOYED + HOUR, None);
    assert_eq!(
        decide(&state, &WINDOW, DEPLOYED + 2 * DAY),
        Verdict::HealthySoFar
    );
}

#[test]
fn the_pause_marker_opens_and_closes_a_pause() {
    let marker = Pause {
        by: "niels".into(),
        at: DEPLOYED + 100,
        reason: None,
    };
    let opened = observe_pause(&observed("0.2.0"), Some(&marker), DEPLOYED + 300);
    assert_eq!(
        opened.pauses,
        vec![Span {
            start: DEPLOYED + 100,
            seen: DEPLOYED + 300,
            end: None
        }]
    );
    let seen_again = observe_pause(&opened, Some(&marker), DEPLOYED + 600);
    assert_eq!(
        observe_pause(&seen_again, None, DEPLOYED + 900).pauses,
        vec![Span {
            start: DEPLOYED + 100,
            seen: DEPLOYED + 600,
            end: Some(DEPLOYED + 600)
        }]
    );
}

#[test]
fn a_failure_between_resume_and_the_next_poll_counts() {
    let marker = Pause {
        by: "niels".into(),
        at: DEPLOYED + 100,
        reason: None,
    };
    let start = record_selfcheck(&observed("0.2.0"), SelfCheckResult::Passed);
    let paused = observe_pause(&start, Some(&marker), DEPLOYED + 200);
    let resumed = observe_pause(&paused, None, DEPLOYED + 1_000);
    let state = fold(&resumed, &WINDOW, &[doc("0.2.0", DEPLOYED + 800, 1, &[])]);
    assert!(withheld_to("0.1.0")(&decide(
        &state,
        &WINDOW,
        DEPLOYED + 1_000
    )));
}

#[test]
fn a_second_failure_after_the_rollback_alerts_instead_of_rolling_back() {
    let state = pinned("0.1.0", &["health_pinned_failure"]);
    let verdict = decide(&state, &WINDOW, DEPLOYED + HOUR);
    assert!(
        matches!(&verdict, Verdict::PinnedFailure { reason } if reason.contains("no second rollback")),
        "{verdict:?}"
    );
    let (_, actions) = settle(&state, &verdict, DEPLOYED + HOUR);
    assert_eq!(events(&actions), vec![AlertEvent::PinnedFailure]);
    assert_eq!(actions.len(), 1);
}

#[test]
fn the_rolled_back_version_running_healthy_is_pinned() {
    let state = pinned("0.1.0", &[]);
    assert_eq!(decide(&state, &WINDOW, DEPLOYED + HOUR), Verdict::Pinned);
}

#[test]
fn a_version_older_than_the_pin_stays_pinned() {
    let state = observe_version(&pinned("0.1.0", &[]), "0.0.9", DEPLOYED);
    assert_eq!(
        state.pin,
        Some(Pin {
            good: "0.1.0".into(),
            rejected: "0.2.0".into(),
            at: DEPLOYED - HOUR
        })
    );
    let failed = record_selfcheck(
        &state,
        SelfCheckResult::Failed {
            reason: "store_opens: no store".into(),
        },
    );
    let verdict = decide(&failed, &WINDOW, DEPLOYED + 60);
    assert!(
        matches!(&verdict, Verdict::PinnedFailure { reason } if reason.contains("no second rollback")),
        "{verdict:?}"
    );
}

#[test]
fn redeploying_the_rejected_version_stays_pinned() {
    let state = pinned("0.2.0", &["health_ok"]);
    assert_eq!(decide(&state, &WINDOW, DEPLOYED + HOUR), Verdict::Pinned);
}

#[test]
fn a_newer_release_clears_the_pin_and_is_judged_normally() {
    let state = observe_version(&pinned("0.1.0", &[]), "0.2.1", DEPLOYED);
    assert_eq!(state.pin, None);
    let failed = record_selfcheck(
        &state,
        SelfCheckResult::Failed {
            reason: "jobs_loaded: none".into(),
        },
    );
    let verdict = decide(&failed, &WINDOW, DEPLOYED + 60);
    assert!(withheld_to("0.1.0")(&verdict), "{verdict:?}");
}

#[test]
fn a_commit_build_of_the_rejected_release_stays_pinned() {
    let state = pinned("0.1.0", &[]);
    let later = observe_version(&state, "0.2.0+cccccccccccc", DEPLOYED);
    assert_eq!(later.pin, state.pin);
    assert!(later.pin.is_some());
}

#[test]
fn a_commit_build_of_a_newer_release_clears_the_pin() {
    let newer = observe_version(&pinned("0.1.0", &[]), "0.2.1+cccccccccccc", DEPLOYED);
    assert_eq!(newer.pin, None);
}

#[test]
fn a_failed_commit_build_is_withheld_whether_or_not_the_clock_is_paused() {
    let failed = record_selfcheck(
        &observed("0.2.0+bbbbbbbbbbbb"),
        SelfCheckResult::Failed {
            reason: "store_opens: no store".into(),
        },
    );
    for state in [failed.clone(), paused(&failed, DEPLOYED, None)] {
        let verdict = decide(&state, &WINDOW, DEPLOYED + 60);
        assert_eq!(
            verdict,
            Verdict::Withheld {
                to: "0.1.0".into(),
                reason: "self-check failed: store_opens: no store".into(),
            }
        );
        let (_, actions) = settle(&state, &verdict, DEPLOYED + 60);
        assert_eq!(events(&actions), vec![AlertEvent::RollbackWithheld]);
    }
}

#[test]
fn observing_the_same_version_keeps_the_deploy() {
    let state = passing(&["health_ok"]);
    assert_eq!(observe_version(&state, "0.2.0", DEPLOYED + DAY), state);
}

#[test]
fn a_legacy_rollback_interrupted_by_a_restart_is_recorded_as_failed() {
    let state = passing(&["health_launchd_failure"]);
    let rolling = with_outcome(
        state.clone(),
        Outcome::RollingBack {
            to: "0.1.0".into(),
            at: DEPLOYED + HOUR,
        },
    );
    let (recovered, actions) = recover(&rolling, DEPLOYED + HOUR + 300);
    assert!(matches!(
        &recovered.deploy.as_ref().unwrap().outcome,
        Some(Outcome::RollbackFailed { error, to, .. })
            if to == "0.1.0" && error.contains("stopped while the rollback ran")
    ));
    assert_eq!(events(&actions), vec![AlertEvent::RollbackFailed]);
    assert_eq!(
        decide(&recovered, &WINDOW, DEPLOYED + 2 * HOUR),
        Verdict::AfterRollback
    );
    assert_eq!(recover(&state, DEPLOYED + HOUR), (state, vec![]));
}

#[test]
fn a_self_check_with_an_unlisted_exit_code_fails() {
    let result = read_selfcheck(Some(2), &fixture("selfcheck_pass"), "0.2.0");
    assert_eq!(
        result,
        SelfCheckResult::Failed {
            reason: "unexpected exit 2".into()
        }
    );
}

#[test]
fn an_unreadable_version_alerts_once_naming_no_version() {
    let (alerted, actions) = unreadable_version(&passing(&["health_ok"]), "exit 1", DEPLOYED);
    assert_eq!(
        actions,
        vec![Action::Alert(Alert {
            event: AlertEvent::CantJudge,
            version: None,
            target: None,
            message: "cannot read the installed version: exit 1".into()
        })]
    );
    assert_eq!(
        unreadable_version(
            &alerted,
            "exit 1, output \"lock held by 4242\"",
            DEPLOYED + 300
        )
        .1,
        vec![]
    );
}

#[test]
fn progress_names_each_stage() {
    let stage = |state: &State, now: i64| progress(state, &WINDOW, now).stage;
    assert_eq!(
        progress(&State::default(), &WINDOW, DEPLOYED),
        Progress {
            stage: Stage::NoDeploy,
            detail: None,
            window_ends_at: None
        }
    );
    assert_eq!(
        stage(&observed("0.2.0"), DEPLOYED),
        Stage::AwaitingSelfcheck
    );
    assert_eq!(
        progress(&passing(&["health_ok"]), &WINDOW, DEPLOYED + HOUR),
        Progress {
            stage: Stage::InWindow,
            detail: None,
            window_ends_at: Some(DEPLOYED + DAY)
        }
    );
    assert_eq!(
        progress(&passing(&["health_ok"]), &WINDOW, DEPLOYED + DAY),
        Progress {
            stage: Stage::Passed,
            detail: None,
            window_ends_at: None
        }
    );
    assert_eq!(
        stage(&passing(&["health_launchd_failure"]), DEPLOYED + HOUR),
        Stage::RollbackWithheld
    );
    assert_eq!(
        stage(&passing(&["health_unhealthy"]), DEPLOYED + HOUR),
        Stage::CantJudge
    );
    assert_eq!(stage(&pinned("0.1.0", &[]), DEPLOYED + HOUR), Stage::Pinned);
    let historical = passing(&["health_launchd_failure"]);
    let rolling = with_outcome(
        historical.clone(),
        Outcome::RollingBack {
            to: "0.1.0".into(),
            at: DEPLOYED,
        },
    );
    assert_eq!(stage(&rolling, DEPLOYED + HOUR), Stage::RollingBack);
    let done = with_outcome(
        historical.clone(),
        Outcome::RolledBack {
            to: "0.1.0".into(),
            at: DEPLOYED,
        },
    );
    assert_eq!(stage(&done, DEPLOYED + HOUR), Stage::RolledBack);
    let failed = with_outcome(
        historical,
        Outcome::RollbackFailed {
            to: "0.1.0".into(),
            at: DEPLOYED,
            error: "exit 1".into(),
        },
    );
    assert_eq!(
        progress(&failed, &WINDOW, DEPLOYED + HOUR)
            .detail
            .as_deref(),
        Some("to 0.1.0: exit 1")
    );
    let withheld = paused(
        &passing(&["health_launchd_failure"]),
        DEPLOYED + 1_500,
        None,
    );
    assert_eq!(stage(&withheld, DEPLOYED + HOUR), Stage::RollbackWithheld);
}

#[test]
fn deploys_keep_a_bounded_record_of_failures() {
    let docs: Vec<String> = (0..150)
        .map(|i| doc("0.2.0", DEPLOYED + 10 * i, 1, &[DEPLOYED + 10 * i + 5]))
        .collect();
    let state = passing_with(&WINDOW, &docs);
    let deploy: &Deploy = state.deploy.as_ref().unwrap();
    assert_eq!(
        (deploy.failures.len(), deploy.missed.len()),
        (RECORD_LIMIT, RECORD_LIMIT)
    );
    assert_eq!(deploy.latest.as_ref().unwrap().at, DEPLOYED + 600 * 150);
}

fn supervised_ok_doc() -> String {
    serde_json::json!({
        "schema_version": 1,
        "version": "0.2.0",
        "commit": null,
        "generated_at": DEPLOYED + 600,
        "status": "ok",
        "warnings": [],
        "latest_pause": null,
        "restart_misses": [],
        "jobs": [
            {
                "name": "clock-tick",
                "expected_interval_secs": 300,
                "last_run_at": DEPLOYED + 300,
                "last_success_at": DEPLOYED + 302,
                "last_error": null,
                "launchd_last_exit": null,
                "failed_runs": [],
                "missed_slots": [],
                "unobserved_slots": [],
                "healthy": true,
                "reason": null
            },
            {
                "name": "clock-nudge",
                "expected_interval_secs": 300,
                "last_run_at": DEPLOYED + 305,
                "last_success_at": DEPLOYED + 306,
                "last_error": null,
                "launchd_last_exit": null,
                "failed_runs": [],
                "missed_slots": [],
                "unobserved_slots": [],
                "healthy": true,
                "reason": null
            }
        ],
        "supervisor": {
            "pid": 12345,
            "started_at": DEPLOYED,
            "updated_at": DEPLOYED + 306,
            "launchd_state": "running",
            "launchd_last_exit": null,
            "startup_error": null,
            "jobs": {
                "tick": {
                    "running": false,
                    "pid": null,
                    "last_started_at": DEPLOYED + 300,
                    "last_finished_at": DEPLOYED + 302,
                    "last_exit": 0,
                    "last_status": "ok",
                    "restarts": 0
                }
            }
        }
    })
    .to_string()
}

#[test]
fn supervised_health_documents_pass_and_count_supervisor_failures_under_schema_v1() {
    let passing_state = passing_with(&WINDOW, &[supervised_ok_doc()]);
    assert_eq!(
        decide(&passing_state, &WINDOW, DEPLOYED + DAY),
        Verdict::Passed
    );

    let failed = serde_json::json!({
        "schema_version": 1,
        "version": "0.2.0",
        "generated_at": DEPLOYED + 900,
        "status": "ok",
        "warnings": [],
        "jobs": [{
            "name": "clock-tick",
            "expected_interval_secs": 300,
            "last_run_at": DEPLOYED + 300,
            "last_success_at": DEPLOYED + 302,
            "last_error": {"at": DEPLOYED + 620, "message": "supervisor reports timeout (exit -15)"},
            "launchd_last_exit": null,
            "failed_runs": [{"started_at": DEPLOYED + 600, "exit": -15}],
            "missed_slots": [],
            "healthy": false,
            "reason": "supervisor reports timeout (exit -15)"
        }],
        "supervisor": {
            "pid": 12345,
            "started_at": DEPLOYED,
            "updated_at": DEPLOYED + 620,
            "launchd_state": "running",
            "launchd_last_exit": null,
            "startup_error": null,
            "jobs": {}
        }
    })
    .to_string();
    let failed_state = record_health(
        &passing_state,
        &read_health(Some(1), &failed),
        &WINDOW,
        DEPLOYED + 900,
    );
    assert!(withheld_to("0.1.0")(&decide(
        &failed_state,
        &WINDOW,
        DEPLOYED + 900
    )));
}

#[test]
fn supervised_startup_error_surfaces_as_cant_judge_under_schema_v1() {
    let passing_state = passing_with(&WINDOW, &[supervised_ok_doc()]);
    let startup_err = serde_json::json!({
        "schema_version": 1,
        "version": "0.2.0",
        "generated_at": DEPLOYED + 900,
        "status": "ok",
        "warnings": ["supervisor startup failed: conflicting LaunchAgents are loaded"],
        "jobs": [{
            "name": "clock-tick",
            "expected_interval_secs": 300,
            "last_run_at": DEPLOYED + 300,
            "last_success_at": DEPLOYED + 302,
            "last_error": null,
            "launchd_last_exit": null,
            "failed_runs": [],
            "missed_slots": [],
            "healthy": false,
            "reason": "supervisor startup failed: conflicting LaunchAgents are loaded"
        }],
        "supervisor": {
            "pid": 12346,
            "started_at": DEPLOYED + 890,
            "updated_at": DEPLOYED + 895,
            "launchd_state": "not running",
            "launchd_last_exit": 1,
            "startup_error": {
                "at": DEPLOYED + 895,
                "message": "conflicting LaunchAgents are loaded"
            },
            "jobs": {}
        }
    })
    .to_string();
    let startup_state = record_health(
        &passing_state,
        &read_health(Some(1), &startup_err),
        &WINDOW,
        DEPLOYED + 900,
    );
    assert!(cant_judge_containing(
        "supervisor startup failed: conflicting LaunchAgents are loaded"
    )(&decide(&startup_state, &WINDOW, DEPLOYED + 900)));
}
