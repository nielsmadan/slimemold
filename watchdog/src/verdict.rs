use std::collections::BTreeSet;

use serde::{Deserialize, Serialize};

use crate::contract::{
    self, HEALTH_SCHEMA, Health, HealthError, HealthStatus, Parsed, Pause, SELFCHECK_SCHEMA,
    SelfCheck, Version,
};

pub const RECORD_LIMIT: usize = 100;

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct State {
    #[serde(default)]
    pub last_good: Option<String>,
    #[serde(default)]
    pub pin: Option<Pin>,
    #[serde(default)]
    pub deploy: Option<Deploy>,
    #[serde(default)]
    pub pauses: Vec<Span>,
    #[serde(default)]
    pub alert_key: Option<String>,
    #[serde(default)]
    pub last_alert: Option<RecordedAlert>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Pin {
    pub good: String,
    pub rejected: String,
    pub at: i64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct Span {
    pub start: i64,
    pub seen: i64,
    pub end: Option<i64>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Deploy {
    pub version: String,
    pub detected_at: i64,
    #[serde(default)]
    pub selfcheck: Option<SelfCheckResult>,
    #[serde(default)]
    pub failures: BTreeSet<Failure>,
    #[serde(default)]
    pub missed: BTreeSet<Missed>,
    #[serde(default)]
    pub latest: Option<Observation>,
    #[serde(default)]
    pub outcome: Option<Outcome>,
}

#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
pub struct Failure {
    pub job: String,
    pub started_at: i64,
    pub exit: i64,
}

#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
pub struct Missed {
    pub job: String,
    pub due: i64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "result", rename_all = "snake_case")]
pub enum SelfCheckResult {
    Passed,
    Failed { reason: String },
    CantJudge { reason: String },
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Observation {
    pub at: i64,
    #[serde(flatten)]
    pub reading: Reading,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "reading", rename_all = "snake_case")]
pub enum Reading {
    Fine,
    CantJudge { reason: String },
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum HealthResult {
    Snapshot { health: Health },
    Error { report: HealthError },
    CantJudge { reason: String },
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "outcome", rename_all = "snake_case")]
pub enum Outcome {
    Passed { at: i64 },
    RollingBack { to: String, at: i64 },
    RolledBack { to: String, at: i64 },
    RollbackFailed { to: String, at: i64, error: String },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Window {
    pub window_secs: u64,
    pub failed_runs_for_rollback: usize,
    pub missed_slots_for_rollback: usize,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Verdict {
    HealthySoFar,
    Passed,
    RollBack { to: String, reason: String },
    Withheld { to: String, reason: String },
    PinnedFailure { reason: String },
    CantJudge { reason: String },
    Pinned,
    AfterRollback,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AlertEvent {
    Rollback,
    RolledBack,
    RollbackFailed,
    RollbackWithheld,
    PinnedFailure,
    CantJudge,
}

impl AlertEvent {
    #[must_use]
    pub fn name(self) -> String {
        serde_json::to_value(self)
            .ok()
            .and_then(|value| value.as_str().map(String::from))
            .unwrap_or_default()
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Alert {
    pub event: AlertEvent,
    pub version: Option<String>,
    pub target: Option<String>,
    pub message: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RecordedAlert {
    #[serde(flatten)]
    pub alert: Alert,
    pub at: i64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Action {
    RollBack { from: String, to: String },
    Alert(Alert),
    Info { message: String },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Stage {
    NoDeploy,
    AwaitingSelfcheck,
    InWindow,
    Passed,
    RollbackDue,
    RollingBack,
    RolledBack,
    RollbackFailed,
    RollbackWithheld,
    Pinned,
    PinnedFailure,
    CantJudge,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Progress {
    pub stage: Stage,
    pub detail: Option<String>,
    pub window_ends_at: Option<i64>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum Judgement {
    Pending,
    Pass,
    Fail(String),
    CantJudge(String),
}

#[must_use]
pub fn read_selfcheck(code: Option<i32>, stdout: &str, version: &str) -> SelfCheckResult {
    let failed = |reason: String| SelfCheckResult::Failed { reason };
    if !matches!(code, Some(0 | 1)) {
        return failed(format!("unexpected {}", contract::exit_text(code)));
    }
    match contract::parse::<SelfCheck>(stdout, SELFCHECK_SCHEMA) {
        Parsed::UnknownSchema(found) => SelfCheckResult::CantJudge {
            reason: format!("unknown schema_version {found}"),
        },
        Parsed::Invalid(err) => failed(format!("no self-check document: {err}")),
        Parsed::Known(doc) if doc.version != version => SelfCheckResult::CantJudge {
            reason: format!(
                "self-check reports version {}, installed {version}",
                doc.version
            ),
        },
        Parsed::Known(doc) => {
            let failing: Vec<String> = doc
                .checks
                .iter()
                .filter(|check| !check.pass)
                .map(|check| format!("{}: {}", check.name, check.message))
                .collect();
            match (code, failing.is_empty(), doc.checks.is_empty()) {
                (_, false, _) => failed(failing.join("; ")),
                (_, true, true) => failed("no checks reported".into()),
                (Some(0), true, false) => SelfCheckResult::Passed,
                (code, true, false) => failed(format!(
                    "{} although every check passed",
                    contract::exit_text(code)
                )),
            }
        }
    }
}

#[must_use]
pub fn read_health(code: Option<i32>, stdout: &str) -> HealthResult {
    let cant = |reason: String| HealthResult::CantJudge { reason };
    let unknown = |found| cant(format!("unknown schema_version {found}"));
    match code {
        Some(0 | 1) => match contract::parse::<Health>(stdout, HEALTH_SCHEMA) {
            Parsed::Known(health) if health.status == Some(HealthStatus::Error) => {
                cant("health status error requires exit 2".into())
            }
            Parsed::Known(health) => HealthResult::Snapshot { health },
            Parsed::UnknownSchema(found) => unknown(found),
            Parsed::Invalid(err) => cant(format!("no health document: {err}")),
        },
        Some(2) => match contract::parse::<HealthError>(stdout, HEALTH_SCHEMA) {
            Parsed::Known(report) if report.status == HealthStatus::Error => {
                HealthResult::Error { report }
            }
            Parsed::Known(_) => cant("exit 2 requires health status error".into()),
            Parsed::UnknownSchema(found) => unknown(found),
            Parsed::Invalid(err) => cant(format!("no health error document: {err}")),
        },
        _ => cant(format!("unexpected {}", contract::exit_text(code))),
    }
}

fn open(pauses: &[Span]) -> bool {
    pauses.last().is_some_and(|span| span.end.is_none())
}

fn is_paused(state: &State) -> bool {
    open(&state.pauses)
}

#[must_use]
pub fn observe_pause(state: &State, marker: Option<&Pause>, now: i64) -> State {
    let since = state
        .deploy
        .as_ref()
        .filter(|deploy| deploy.outcome.is_none())
        .map_or(now, |deploy| deploy.detected_at);
    let kept = state
        .pauses
        .iter()
        .filter(|span| span.end.is_none_or(|end| end >= since))
        .copied();
    // A pause ends at the last poll that saw the marker: runs after an unseen resume must count.
    let pauses = match (marker, is_paused(state)) {
        (Some(pause), false) => kept
            .chain([Span {
                start: pause.at.min(now),
                seen: now,
                end: None,
            }])
            .collect(),
        (Some(_), true) => kept
            .map(|span| match span.end {
                None => Span { seen: now, ..span },
                Some(_) => span,
            })
            .collect(),
        (None, true) => kept
            .map(|span| Span {
                end: Some(span.end.unwrap_or(span.seen)),
                ..span
            })
            .collect(),
        (None, false) => kept.collect(),
    };
    State {
        pauses,
        ..state.clone()
    }
}

#[must_use]
pub fn observe_version(state: &State, version: &str, now: i64) -> State {
    if state.deploy.as_ref().is_some_and(|d| d.version == version) {
        return state.clone();
    }
    State {
        pin: state.pin.clone().filter(|pin| holds(pin, version)),
        deploy: Some(Deploy {
            version: version.to_string(),
            detected_at: now,
            selfcheck: None,
            failures: BTreeSet::new(),
            missed: BTreeSet::new(),
            latest: None,
            outcome: None,
        }),
        ..state.clone()
    }
}

#[must_use]
pub(crate) fn needs_selfcheck(state: &State) -> bool {
    !is_paused(state)
        && state.deploy.as_ref().is_some_and(|deploy| {
            matches!(
                deploy.selfcheck,
                None | Some(SelfCheckResult::CantJudge { .. })
            )
        })
}

#[must_use]
pub(crate) fn needs_health(state: &State) -> bool {
    !is_paused(state)
        && state.deploy.as_ref().is_some_and(|deploy| {
            deploy.outcome.is_none() && deploy.selfcheck == Some(SelfCheckResult::Passed)
        })
}

#[must_use]
pub fn record_selfcheck(state: &State, result: SelfCheckResult) -> State {
    with_deploy(state, |deploy| Deploy {
        selfcheck: Some(result),
        ..deploy.clone()
    })
}

#[must_use]
pub fn record_health(state: &State, result: &HealthResult, window: &Window, now: i64) -> State {
    with_deploy(state, |deploy| {
        let counts = |at: i64| counts(deploy, &state.pauses, window, now, at);
        let (failures, missed) = match result {
            HealthResult::Snapshot { health } if health.version == deploy.version => (
                merge(
                    &deploy.failures,
                    job_failures(health).filter(|f| counts(f.started_at)),
                    |f| (f.job.clone(), f.started_at),
                ),
                merge(
                    &deploy.missed,
                    missed_slots(health).filter(|m| counts(m.due)),
                    Missed::clone,
                ),
            ),
            _ => (deploy.failures.clone(), deploy.missed.clone()),
        };
        Deploy {
            failures,
            missed,
            latest: Some(Observation {
                at: now,
                reading: reading(&deploy.version, result, |at| at <= now && counts(at)),
            }),
            ..deploy.clone()
        }
    })
}

#[must_use]
pub fn decide(state: &State, window: &Window, now: i64) -> Verdict {
    let Some(deploy) = &state.deploy else {
        return Verdict::CantJudge {
            reason: "no deploy observed yet".into(),
        };
    };
    if matches!(
        deploy.outcome,
        Some(
            Outcome::RollingBack { .. }
                | Outcome::RolledBack { .. }
                | Outcome::RollbackFailed { .. }
        )
    ) {
        return Verdict::AfterRollback;
    }
    let judgement = judge(deploy, &state.pauses, window, now);
    if let Some(pin) = state.pin.as_ref().filter(|pin| holds(pin, &deploy.version)) {
        return match judgement {
            Judgement::Fail(reason) => Verdict::PinnedFailure {
                reason: format!(
                    "{} is failing while pinned to {} after the rollback from {}; no second rollback: {reason}",
                    deploy.version, pin.good, pin.rejected
                ),
            },
            Judgement::CantJudge(reason) => Verdict::CantJudge { reason },
            Judgement::Pending | Judgement::Pass => Verdict::Pinned,
        };
    }
    if matches!(deploy.outcome, Some(Outcome::Passed { .. })) {
        return Verdict::Passed;
    }
    match judgement {
        Judgement::Pending => Verdict::HealthySoFar,
        Judgement::Pass => Verdict::Passed,
        Judgement::CantJudge(reason) => Verdict::CantJudge { reason },
        Judgement::Fail(reason) => match &state.last_good {
            None => Verdict::CantJudge {
                reason: format!("{reason}; no last good version to roll back to"),
            },
            Some(good) if *good == deploy.version => Verdict::CantJudge {
                reason: format!("{reason}; {good} is already the last good version"),
            },
            Some(good) if is_paused(state) => Verdict::Withheld {
                to: good.clone(),
                reason,
            },
            Some(good) => Verdict::RollBack {
                to: good.clone(),
                reason,
            },
        },
    }
}

#[must_use]
pub fn settle(state: &State, verdict: &Verdict, now: i64) -> (State, Vec<Action>) {
    let version = state.deploy.as_ref().map(|deploy| deploy.version.clone());
    let named = |message: &str| {
        version
            .as_ref()
            .map_or_else(|| message.to_string(), |v| format!("{v}: {message}"))
    };
    match (verdict, &state.deploy) {
        (Verdict::Passed, Some(deploy)) if deploy.outcome.is_none() => (
            State {
                last_good: Some(deploy.version.clone()),
                deploy: Some(Deploy {
                    outcome: Some(Outcome::Passed { at: now }),
                    ..deploy.clone()
                }),
                alert_key: None,
                ..state.clone()
            },
            vec![Action::Info {
                message: format!("{} passed its health window", deploy.version),
            }],
        ),
        (Verdict::RollBack { to, reason }, Some(deploy)) => {
            let alert = Alert {
                event: AlertEvent::Rollback,
                version: version.clone(),
                target: Some(to.clone()),
                message: format!("rolling back {} to {to}: {reason}", deploy.version),
            };
            (
                State {
                    pin: Some(Pin {
                        good: to.clone(),
                        rejected: deploy.version.clone(),
                        at: now,
                    }),
                    deploy: Some(Deploy {
                        outcome: Some(Outcome::RollingBack {
                            to: to.clone(),
                            at: now,
                        }),
                        ..deploy.clone()
                    }),
                    alert_key: None,
                    last_alert: Some(RecordedAlert {
                        alert: alert.clone(),
                        at: now,
                    }),
                    ..state.clone()
                },
                vec![
                    Action::Alert(alert),
                    Action::RollBack {
                        from: deploy.version.clone(),
                        to: to.clone(),
                    },
                ],
            )
        }
        (Verdict::Withheld { to, reason }, _) => raise(
            state,
            Alert {
                event: AlertEvent::RollbackWithheld,
                version: version.clone(),
                target: Some(to.clone()),
                message: named(&format!("{reason}; rollback to {to} withheld while paused")),
            },
            now,
        ),
        (Verdict::PinnedFailure { reason }, _) => raise(
            state,
            Alert {
                event: AlertEvent::PinnedFailure,
                version: version.clone(),
                target: None,
                message: reason.clone(),
            },
            now,
        ),
        (Verdict::CantJudge { reason }, _) => raise(
            state,
            Alert {
                event: AlertEvent::CantJudge,
                version: version.clone(),
                target: None,
                message: named(reason),
            },
            now,
        ),
        _ => (
            State {
                alert_key: None,
                ..state.clone()
            },
            vec![],
        ),
    }
}

#[must_use]
pub fn unreadable_version(state: &State, reason: &str, now: i64) -> (State, Vec<Action>) {
    raise_keyed(
        state,
        Alert {
            event: AlertEvent::CantJudge,
            version: None,
            target: None,
            message: format!("cannot read the installed version: {reason}"),
        },
        "cant_judge: cannot read the installed version".into(),
        now,
    )
}

#[must_use]
pub fn recover(state: &State, now: i64) -> (State, Vec<Action>) {
    match &state.deploy {
        Some(Deploy {
            version,
            outcome: Some(Outcome::RollingBack { to, .. }),
            ..
        }) => after_rollback(
            state,
            version,
            to,
            Err("the watchdog stopped while the rollback ran; check the installed version".into()),
            now,
        ),
        _ => (state.clone(), vec![]),
    }
}

#[must_use]
pub fn after_rollback(
    state: &State,
    from: &str,
    to: &str,
    result: Result<(), String>,
    now: i64,
) -> (State, Vec<Action>) {
    let (outcome, event, message) = match result {
        Ok(()) => (
            Outcome::RolledBack {
                to: to.to_string(),
                at: now,
            },
            AlertEvent::RolledBack,
            format!("rolled back {from} to {to}"),
        ),
        Err(error) => (
            Outcome::RollbackFailed {
                to: to.to_string(),
                at: now,
                error: error.clone(),
            },
            AlertEvent::RollbackFailed,
            format!("rollback of {from} to {to} failed: {error}"),
        ),
    };
    let alert = Alert {
        event,
        version: Some(from.to_string()),
        target: Some(to.to_string()),
        message,
    };
    (
        State {
            last_alert: Some(RecordedAlert {
                alert: alert.clone(),
                at: now,
            }),
            ..with_deploy(state, |deploy| Deploy {
                outcome: Some(outcome),
                ..deploy.clone()
            })
        },
        vec![Action::Alert(alert)],
    )
}

#[must_use]
pub fn progress(state: &State, window: &Window, now: i64) -> Progress {
    let Some(deploy) = &state.deploy else {
        return Progress {
            stage: Stage::NoDeploy,
            detail: None,
            window_ends_at: None,
        };
    };
    let (kind, detail) = match (&deploy.outcome, decide(state, window, now)) {
        (Some(Outcome::RollingBack { to, .. }), _) => {
            (Stage::RollingBack, Some(format!("to {to}")))
        }
        (Some(Outcome::RolledBack { to, .. }), _) => (Stage::RolledBack, Some(format!("to {to}"))),
        (Some(Outcome::RollbackFailed { to, error, .. }), _) => {
            (Stage::RollbackFailed, Some(format!("to {to}: {error}")))
        }
        (Some(Outcome::Passed { .. }), _) | (_, Verdict::Passed) => (Stage::Passed, None),
        (_, Verdict::HealthySoFar) if deploy.selfcheck.is_none() => {
            (Stage::AwaitingSelfcheck, None)
        }
        (_, Verdict::HealthySoFar) => (Stage::InWindow, None),
        (_, Verdict::RollBack { to, reason }) => {
            (Stage::RollbackDue, Some(format!("to {to}: {reason}")))
        }
        (_, Verdict::Withheld { to, reason }) => {
            (Stage::RollbackWithheld, Some(format!("to {to}: {reason}")))
        }
        (_, Verdict::PinnedFailure { reason }) => (Stage::PinnedFailure, Some(reason)),
        (_, Verdict::CantJudge { reason }) => (Stage::CantJudge, Some(reason)),
        (_, Verdict::Pinned | Verdict::AfterRollback) => (Stage::Pinned, None),
    };
    Progress {
        stage: kind,
        detail,
        window_ends_at: matches!(kind, Stage::AwaitingSelfcheck | Stage::InWindow)
            .then(|| window_end(deploy, &state.pauses, window, now)),
    }
}

#[must_use]
pub fn summary(verdict: &Verdict) -> String {
    match verdict {
        Verdict::HealthySoFar => "healthy so far".into(),
        Verdict::Passed => "passed".into(),
        Verdict::RollBack { to, reason } => format!("roll back to {to}: {reason}"),
        Verdict::Withheld { to, reason } => {
            format!("rollback to {to} withheld while paused: {reason}")
        }
        Verdict::PinnedFailure { reason } => format!("failing while pinned: {reason}"),
        Verdict::CantJudge { reason } => format!("can't judge: {reason}"),
        Verdict::Pinned => "pinned".into(),
        Verdict::AfterRollback => "rollback already attempted; waiting for a new version".into(),
    }
}

fn window_end(deploy: &Deploy, pauses: &[Span], window: &Window, now: i64) -> i64 {
    let start = deploy.detected_at;
    pauses.iter().fold(
        start.saturating_add(secs(window.window_secs)),
        |end, span| {
            let from = span.start.max(start);
            let to = span.end.unwrap_or(now).max(from);
            if from > end {
                end
            } else {
                end.saturating_add(to - from)
            }
        },
    )
}

fn raise(state: &State, alert: Alert, now: i64) -> (State, Vec<Action>) {
    let key = format!("{}: {}", alert.event.name(), alert.message);
    raise_keyed(state, alert, key, now)
}

fn raise_keyed(state: &State, alert: Alert, key: String, now: i64) -> (State, Vec<Action>) {
    if state.alert_key.as_ref() == Some(&key) {
        return (state.clone(), vec![]);
    }
    (
        State {
            alert_key: Some(key),
            last_alert: Some(RecordedAlert {
                alert: alert.clone(),
                at: now,
            }),
            ..state.clone()
        },
        vec![Action::Alert(alert)],
    )
}

fn merge<T: Ord + Clone, K: Ord>(
    kept: &BTreeSet<T>,
    new: impl Iterator<Item = T>,
    key: impl Fn(&T) -> K,
) -> BTreeSet<T> {
    let mut keys = BTreeSet::new();
    let mut merged = BTreeSet::new();
    for item in kept.iter().cloned().chain(new) {
        if merged.len() == RECORD_LIMIT {
            break;
        }
        if keys.insert(key(&item)) {
            merged.insert(item);
        }
    }
    merged
}

fn with_deploy(state: &State, change: impl FnOnce(&Deploy) -> Deploy) -> State {
    State {
        deploy: state.deploy.as_ref().map(change),
        ..state.clone()
    }
}

fn holds(pin: &Pin, version: &str) -> bool {
    match (Version::parse(version), Version::parse(&pin.rejected)) {
        (Some(version), Some(rejected)) => version <= rejected,
        _ => true,
    }
}

fn counts(deploy: &Deploy, pauses: &[Span], window: &Window, now: i64, at: i64) -> bool {
    let in_pause = pauses
        .iter()
        .any(|span| span.start <= at && span.end.is_none_or(|end| at <= end));
    !in_pause && (deploy.detected_at..=window_end(deploy, pauses, window, now)).contains(&at)
}

fn job_failures(health: &Health) -> impl Iterator<Item = Failure> + '_ {
    health.jobs.iter().flat_map(|job| {
        let launchd = match (job.last_run_at, job.launchd_last_exit) {
            (Some(started_at), Some(exit)) if exit != 0 => Some((started_at, exit)),
            _ => None,
        };
        launchd
            .into_iter()
            .chain(job.failed_runs.iter().map(|run| (run.started_at, run.exit)))
            .map(|(started_at, exit)| Failure {
                job: job.name.clone(),
                started_at,
                exit,
            })
    })
}

fn missed_slots(health: &Health) -> impl Iterator<Item = Missed> + '_ {
    health.jobs.iter().flat_map(|job| {
        job.missed_slots.iter().map(|&due| Missed {
            job: job.name.clone(),
            due,
        })
    })
}

fn reading(version: &str, result: &HealthResult, counts_restart: impl Fn(i64) -> bool) -> Reading {
    let cant = |reason: String| Reading::CantJudge { reason };
    match result {
        HealthResult::CantJudge { reason } => cant(format!("health: {reason}")),
        HealthResult::Error { report } if report.version != version => cant(format!(
            "health reports version {}, deployed {version}",
            report.version
        )),
        HealthResult::Error { report } => cant(format!(
            "health: {}: {}",
            report.error.code, report.error.message
        )),
        HealthResult::Snapshot { health } if health.version != version => cant(format!(
            "health reports version {}, deployed {version}",
            health.version
        )),
        HealthResult::Snapshot { health } if health.jobs.is_empty() => {
            cant("health lists no jobs".into())
        }
        HealthResult::Snapshot { health } => health
            .jobs
            .iter()
            .find(|job| {
                let explained = job.launchd_last_exit.is_some_and(|exit| exit != 0)
                    || !job.failed_runs.is_empty()
                    || !job.missed_slots.is_empty();
                !job.healthy && !explained
            })
            .map_or_else(
                || restart_reading(health, counts_restart),
                |job| {
                    cant(format!(
                        "job {} is unhealthy: {}",
                        job.name,
                        job.reason.as_deref().unwrap_or("no reason given")
                    ))
                },
            ),
    }
}

fn restart_reading(health: &Health, counts: impl Fn(i64) -> bool) -> Reading {
    let overdue: BTreeSet<_> = health
        .restart_misses
        .iter()
        .flatten()
        .filter(|miss| {
            (miss.due_at..=health.generated_at).contains(&miss.deadline_at)
                && counts(miss.deadline_at)
        })
        .map(|miss| {
            format!(
                "{} due {} (recovery ended {})",
                miss.agent, miss.due_at, miss.deadline_at
            )
        })
        .collect();
    if overdue.is_empty() {
        Reading::Fine
    } else {
        Reading::CantJudge {
            reason: format!(
                "missed steward restarts: {}",
                overdue.into_iter().collect::<Vec<_>>().join(", ")
            ),
        }
    }
}

fn judge(deploy: &Deploy, pauses: &[Span], window: &Window, now: i64) -> Judgement {
    match &deploy.selfcheck {
        None => return Judgement::Pending,
        Some(SelfCheckResult::Failed { reason }) => {
            return Judgement::Fail(format!("self-check failed: {reason}"));
        }
        Some(SelfCheckResult::CantJudge { reason }) => {
            return Judgement::CantJudge(format!("self-check: {reason}"));
        }
        Some(SelfCheckResult::Passed) => {}
    }
    let counts = |at: i64| counts(deploy, pauses, window, now, at);
    let failures: Vec<String> = deploy
        .failures
        .iter()
        .filter(|f| counts(f.started_at))
        .map(|f| format!("{} exited {} at {}", f.job, f.exit, f.started_at))
        .collect();
    if failures.len() >= window.failed_runs_for_rollback {
        return Judgement::Fail(format!("failed job runs: {}", failures.join(", ")));
    }
    let missed: Vec<String> = deploy
        .missed
        .iter()
        .filter(|m| counts(m.due))
        .map(|m| format!("{} due {}", m.job, m.due))
        .collect();
    if missed.len() >= window.missed_slots_for_rollback {
        return Judgement::Fail(format!("missed scheduler slots: {}", missed.join(", ")));
    }
    let end = window_end(deploy, pauses, window, now);
    match &deploy.latest {
        None if now >= end => Judgement::CantJudge("no health document during the window".into()),
        Some(Observation {
            reading: Reading::CantJudge { reason },
            ..
        }) => Judgement::CantJudge(reason.clone()),
        Some(_) if !open(pauses) && now >= end => Judgement::Pass,
        _ => Judgement::Pending,
    }
}

fn secs(value: u64) -> i64 {
    i64::try_from(value).unwrap_or(i64::MAX)
}
