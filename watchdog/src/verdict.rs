use std::collections::BTreeSet;

use serde::{Deserialize, Serialize};

use crate::contract::{
    self, Build, HEALTH_SCHEMA, Health, HealthError, HealthStatus, Job, Parsed, Pause, RestartMiss,
    SELFCHECK_SCHEMA, SelfCheck,
};

pub const RECORD_LIMIT: usize = 100;
const RESTART_HISTORY: i64 = 86_400;
const STOPPED_INTERVALS: i64 = 2;
const RESUME_INTERVALS: i64 = 3;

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
    #[serde(default, skip_serializing_if = "BTreeSet::is_empty")]
    pub health_alert_keys: BTreeSet<HealthKey>,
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
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub diagnostics: Option<Vec<HealthDiagnostic>>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub restarting: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum HealthKey {
    Report(String),
    Job(String),
    Restart(RestartMiss),
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct HealthDiagnostic {
    key: HealthKey,
    detail: String,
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
    Alert(Alert),
    HealthAlert {
        alert: Alert,
        keys: BTreeSet<HealthKey>,
    },
    Info {
        message: String,
    },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Stage {
    NoDeploy,
    AwaitingSelfcheck,
    InWindow,
    Passed,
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
        .map_or_else(
            || now.saturating_sub(RESTART_HISTORY),
            |deploy| deploy.detected_at,
        );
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
            health_alert_keys: BTreeSet::new(),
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
            matches!(deploy.outcome, None | Some(Outcome::Passed { .. }))
                && deploy.selfcheck.is_some()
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
        let watch = Watch {
            deploy,
            pauses: &state.pauses,
            window,
            now,
        };
        let diagnostics = health_diagnostics(result, &watch);
        let reading = diagnostic_summary(diagnostics.iter())
            .map_or(Reading::Fine, |reason| Reading::CantJudge { reason });
        Deploy {
            failures,
            missed,
            latest: Some(Observation {
                at: now,
                reading,
                diagnostics: Some(diagnostics),
                restarting: matches!(result, HealthResult::Snapshot { health }
                    if health.jobs.iter().any(|job| !job.healthy && watch.is_restarting(job))),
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
            Some(good) => Verdict::Withheld {
                to: good.clone(),
                reason,
            },
        },
    }
}

#[must_use]
pub fn settle(state: &State, verdict: &Verdict, now: i64) -> (State, Vec<Action>) {
    let (settled, mut actions) = settle_verdict(state, verdict, now);
    let (noted, health_alert) = settle_diagnostics(&settled, now);
    actions.extend(health_alert);
    (noted, actions)
}

fn settle_verdict(state: &State, verdict: &Verdict, now: i64) -> (State, Vec<Action>) {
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
        (Verdict::Withheld { to, reason }, _) => raise(
            state,
            Alert {
                event: AlertEvent::RollbackWithheld,
                version: version.clone(),
                target: Some(to.clone()),
                message: named(&withheld_detail(to, reason)),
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
        (Verdict::CantJudge { reason }, deploy) if !health_explains(deploy.as_ref(), reason) => {
            raise(
                state,
                Alert {
                    event: AlertEvent::CantJudge,
                    version: version.clone(),
                    target: None,
                    message: named(reason),
                },
                now,
            )
        }
        _ => (
            State {
                alert_key: None,
                ..state.clone()
            },
            vec![],
        ),
    }
}

fn health_explains(deploy: Option<&Deploy>, reason: &str) -> bool {
    matches!(
        deploy.and_then(|deploy| deploy.latest.as_ref()),
        Some(Observation {
            reading: Reading::CantJudge { reason: health },
            diagnostics: Some(_),
            ..
        }) if health == reason
    )
}

fn settle_diagnostics(state: &State, now: i64) -> (State, Option<Action>) {
    let Some(deploy) = &state.deploy else {
        return (state.clone(), None);
    };
    let Some(Observation {
        at,
        diagnostics: Some(diagnostics),
        ..
    }) = &deploy.latest
    else {
        return (state.clone(), None);
    };
    let new: Vec<_> = diagnostics
        .iter()
        .filter(|item| !deploy.health_alert_keys.contains(&item.key))
        .collect();
    let alert = diagnostic_summary(new.iter().copied()).map(|message| Alert {
        event: AlertEvent::CantJudge,
        version: Some(deploy.version.clone()),
        target: None,
        message: format!("{}: {message}", deploy.version),
    });
    let readable = diagnostics
        .iter()
        .all(|item| !matches!(item.key, HealthKey::Report(_)));
    let keys = deploy.health_alert_keys.iter().filter(|key| match key {
        HealthKey::Report(_) => false,
        HealthKey::Job(_) => !readable,
        HealthKey::Restart(miss) => miss.deadline_at >= at.saturating_sub(RESTART_HISTORY),
    });
    let health_alert_keys = keys
        .cloned()
        .chain(diagnostics.iter().map(|item| item.key.clone()))
        .collect();
    let next = State {
        deploy: Some(Deploy {
            health_alert_keys,
            ..deploy.clone()
        }),
        last_alert: alert
            .as_ref()
            .map(|alert| RecordedAlert {
                alert: alert.clone(),
                at: now,
            })
            .or_else(|| state.last_alert.clone()),
        ..state.clone()
    };
    let action = alert.map(|alert| Action::HealthAlert {
        alert,
        keys: new.iter().map(|item| item.key.clone()).collect(),
    });
    (next, action)
}

// Forgets an alert that could not be delivered, so the next poll raises it again if it still holds.
#[must_use]
pub(crate) fn unreported(state: &State, action: &Action) -> State {
    match action {
        Action::Alert(_) => State {
            alert_key: None,
            ..state.clone()
        },
        Action::HealthAlert { keys, .. } => with_deploy(state, |deploy| Deploy {
            health_alert_keys: &deploy.health_alert_keys - keys,
            ..deploy.clone()
        }),
        Action::Info { .. } => state.clone(),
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
    let Some(deploy) = &state.deploy else {
        return (state.clone(), vec![]);
    };
    let Some(Outcome::RollingBack { to, .. }) = &deploy.outcome else {
        return (state.clone(), vec![]);
    };
    let error = "the watchdog stopped while the rollback ran; check the installed version";
    let alert = Alert {
        event: AlertEvent::RollbackFailed,
        version: Some(deploy.version.clone()),
        target: Some(to.clone()),
        message: format!("rollback of {} to {to} failed: {error}", deploy.version),
    };
    (
        State {
            last_alert: Some(RecordedAlert {
                alert: alert.clone(),
                at: now,
            }),
            deploy: Some(Deploy {
                outcome: Some(Outcome::RollbackFailed {
                    to: to.clone(),
                    at: now,
                    error: error.into(),
                }),
                ..deploy.clone()
            }),
            ..state.clone()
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
        (_, Verdict::Withheld { to, reason }) => {
            (Stage::RollbackWithheld, Some(withheld_detail(&to, &reason)))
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
        Verdict::Withheld { to, reason } => withheld_detail(to, reason),
        Verdict::PinnedFailure { reason } => format!("failing while pinned: {reason}"),
        Verdict::CantJudge { reason } => format!("can't judge: {reason}"),
        Verdict::Pinned => "pinned".into(),
        Verdict::AfterRollback => "rollback already attempted; waiting for a new version".into(),
    }
}

fn withheld_detail(to: &str, reason: &str) -> String {
    format!(
        "{reason}; rollback to {to} withheld: diagnose and repair first; operator approval required"
    )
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
    match (Build::parse(version), Build::parse(&pin.rejected)) {
        (Some(version), Some(rejected)) => version.release <= rejected.release,
        _ => true,
    }
}

fn in_pause(pauses: &[Span], at: i64) -> bool {
    pauses
        .iter()
        .any(|span| span.start <= at && span.end.is_none_or(|end| at <= end))
}

fn counts(deploy: &Deploy, pauses: &[Span], window: &Window, now: i64, at: i64) -> bool {
    !in_pause(pauses, at)
        && (deploy.detected_at..=window_end(deploy, pauses, window, now)).contains(&at)
}

struct Watch<'a> {
    deploy: &'a Deploy,
    pauses: &'a [Span],
    window: &'a Window,
    now: i64,
}

impl Watch<'_> {
    fn counts_restart(&self, deadline: i64) -> bool {
        let since = self
            .deploy
            .detected_at
            .max(self.now.saturating_sub(RESTART_HISTORY));
        (since..=self.now).contains(&deadline) && !in_pause(self.pauses, deadline)
    }

    // A job needs time to run again once a pause ends.
    fn is_restarting(&self, job: &Job) -> bool {
        job.expected_interval_secs.is_some_and(|interval| {
            let settled = self
                .now
                .saturating_sub(secs(interval).saturating_mul(RESUME_INTERVALS));
            self.pauses
                .iter()
                .any(|span| span.end.is_none_or(|end| end >= settled))
        })
    }

    // The verdict reports failed runs only of a deploy it is still judging, and never a stopped job.
    fn is_explained(&self, job: &Job, generated_at: i64) -> bool {
        let stopped = job.expected_interval_secs.is_some_and(|interval| {
            job.last_success_at.is_none_or(|success| {
                generated_at.saturating_sub(success)
                    > secs(interval).saturating_mul(STOPPED_INTERVALS)
            })
        });
        let failed = job.launchd_last_exit.is_some_and(|exit| exit != 0)
            || !job.failed_runs.is_empty()
            || !job.missed_slots.is_empty();
        let judged = self.deploy.outcome.is_none()
            && self.deploy.selfcheck == Some(SelfCheckResult::Passed)
            && self.now <= window_end(self.deploy, self.pauses, self.window, self.now);
        judged && failed && !stopped
    }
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

fn health_diagnostics(result: &HealthResult, watch: &Watch) -> Vec<HealthDiagnostic> {
    let version = watch.deploy.version.as_str();
    let problem = |detail: String| {
        vec![HealthDiagnostic {
            key: HealthKey::Report(detail.clone()),
            detail,
        }]
    };
    let version_problem = |found: &str| {
        problem(format!(
            "health reports version {found}, deployed {version}"
        ))
    };
    match result {
        HealthResult::CantJudge { reason } => problem(format!("health: {reason}")),
        HealthResult::Error { report } if report.version != version => {
            version_problem(&report.version)
        }
        HealthResult::Error { report } => vec![HealthDiagnostic {
            key: HealthKey::Report(format!("health error {}", report.error.code)),
            detail: format!("health: {}: {}", report.error.code, report.error.message),
        }],
        HealthResult::Snapshot { health } if health.version != version => {
            version_problem(&health.version)
        }
        HealthResult::Snapshot { health } if health.jobs.is_empty() => {
            problem("health lists no jobs".into())
        }
        HealthResult::Snapshot { health } => snapshot_diagnostics(health, watch),
    }
}

fn snapshot_diagnostics(health: &Health, watch: &Watch) -> Vec<HealthDiagnostic> {
    let jobs = health.jobs.iter().filter(|job| {
        !job.healthy && !watch.is_restarting(job) && !watch.is_explained(job, health.generated_at)
    });
    let restarts: BTreeSet<_> = health
        .restart_misses
        .iter()
        .flatten()
        .filter(|miss| {
            (miss.due_at..=health.generated_at).contains(&miss.deadline_at)
                && watch.counts_restart(miss.deadline_at)
        })
        .collect();
    jobs.map(|job| HealthDiagnostic {
        key: HealthKey::Job(job.name.clone()),
        detail: format!(
            "job {} is unhealthy: {}",
            job.name,
            job.reason.as_deref().unwrap_or("no reason given")
        ),
    })
    .chain(restarts.into_iter().map(|miss| HealthDiagnostic {
        key: HealthKey::Restart(miss.clone()),
        detail: format!(
            "{} due {} (recovery ended {})",
            miss.agent, miss.due_at, miss.deadline_at
        ),
    }))
    .collect()
}

fn diagnostic_summary<'a>(
    diagnostics: impl Iterator<Item = &'a HealthDiagnostic>,
) -> Option<String> {
    let mut reasons = Vec::new();
    let mut restarts = Vec::new();
    for diagnostic in diagnostics {
        if matches!(diagnostic.key, HealthKey::Restart(_)) {
            restarts.push(diagnostic.detail.as_str());
        } else {
            reasons.push(diagnostic.detail.clone());
        }
    }
    if !restarts.is_empty() {
        reasons.push(format!("missed steward restarts: {}", restarts.join(", ")));
    }
    (!reasons.is_empty()).then(|| reasons.join("; "))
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
    // Naming only the runs that decided keeps a job that goes on failing to one alert.
    if let Some(deciding) = failures.get(..window.failed_runs_for_rollback) {
        return Judgement::Fail(format!("failed job runs: {}", deciding.join(", ")));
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
        Some(latest) if !open(pauses) && !latest.restarting && now >= end => Judgement::Pass,
        _ => Judgement::Pending,
    }
}

fn secs(value: u64) -> i64 {
    i64::try_from(value).unwrap_or(i64::MAX)
}
