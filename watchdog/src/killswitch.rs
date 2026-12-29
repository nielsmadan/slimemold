use std::env;

use serde::Serialize;

use crate::config::Config;
use crate::contract::{self, Pause};
use crate::runner;
use crate::store::{self, MarkerRemoval, Store};
use crate::timefmt::utc;
use crate::verdict::{self, Pin, Progress, RecordedAlert, Stage, State};

pub const STATUS_SCHEMA: u64 = 1;

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Status {
    pub schema_version: u64,
    pub paused: Option<Pause>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pause_error: Option<String>,
    pub deploy_version: Option<String>,
    pub stage: Stage,
    pub stage_detail: Option<String>,
    pub window_ends_at: Option<i64>,
    pub last_alert: Option<RecordedAlert>,
    pub last_good: Option<String>,
    pub pin: Option<Pin>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Outcomes {
    pub lines: Vec<String>,
    pub failed: bool,
    pub took_effect: bool,
}

#[must_use]
pub fn who() -> String {
    ["SUDO_USER", "USER"]
        .iter()
        .find_map(|key| env::var(key).ok().filter(|v| !v.is_empty()))
        .unwrap_or_else(|| "unknown".into())
}

pub fn pause(
    config: &Config,
    who: &str,
    reason: Option<String>,
    now: i64,
) -> Result<Outcomes, String> {
    let (head, marked) = match store::read_marker(&config.pause_marker, now) {
        Ok(Some(existing)) => {
            let ignored = match &reason {
                Some(new) if existing.reason.as_ref() != Some(new) => {
                    "; the new reason was not recorded"
                }
                _ => "",
            };
            (
                format!(
                    "already paused by {} since {}{ignored}; pause commands run again",
                    existing.by,
                    utc(existing.at)
                ),
                true,
            )
        }
        Ok(None) => {
            let record = Pause {
                by: who.to_string(),
                at: now,
                reason,
            };
            match store::write_marker(&config.pause_marker, &record) {
                Ok(()) => (
                    format!("paused by {} at {}", record.by, utc(record.at)),
                    true,
                ),
                Err(err) => (format!("FAILED to write the pause marker: {err}"), false),
            }
        }
        Err(err) => (format!("FAILED to check the pause marker: {err}"), false),
    };
    let outcomes = run_all(config, &config.commands.pause, head);
    Ok(Outcomes {
        failed: outcomes.failed || !marked,
        took_effect: outcomes.took_effect || marked,
        ..outcomes
    })
}

pub fn resume(config: &Config) -> Result<Outcomes, String> {
    match store::remove_marker(&config.pause_marker)? {
        MarkerRemoval::Absent => Ok(Outcomes {
            lines: vec!["not paused".into()],
            failed: false,
            took_effect: false,
        }),
        MarkerRemoval::Removed => Ok(Outcomes {
            took_effect: true,
            ..run_all(config, &config.commands.resume, "resumed".into())
        }),
        MarkerRemoval::RemovedButUnverified(err) => Ok(Outcomes {
            lines: vec![format!(
                "removed the pause marker, but could not verify its directory: {err}. Restore the directory, run pause to recreate the marker, then run resume."
            )],
            failed: true,
            took_effect: true,
        }),
    }
}

pub fn clear_pin(config: &Config) -> Result<String, String> {
    let locked = Store::new(&config.state_dir).lock()?;
    let Some(pin) = &locked.state.pin else {
        return Ok("no pin set".into());
    };
    let message = format!(
        "cleared the pin to {} (rejected {})",
        pin.good, pin.rejected
    );
    locked.save(&State {
        pin: None,
        ..locked.state.clone()
    })?;
    Ok(message)
}

pub fn status(config: &Config, now: i64) -> Result<Status, String> {
    let marker = store::read_marker(&config.pause_marker, now);
    let (state, state_error) = match Store::new(&config.state_dir).read() {
        Ok(state) => (state, None),
        Err(err) if marker.is_err() => (State::default(), Some(err)),
        Err(err) => return Err(err),
    };
    let (paused, pause_error, progress) = match marker {
        Ok(paused) => {
            let observed = verdict::observe_pause(&state, paused.as_ref(), now);
            let progress = verdict::progress(&observed, &config.window(), now);
            (paused, None, progress)
        }
        Err(err) => {
            let reason = format!("the pause marker cannot be checked: {err}");
            let paused = Pause {
                by: "unknown".into(),
                at: now,
                reason: Some(format!(
                    "{reason}. Slime Mold holds work until it can be checked."
                )),
            };
            let detail = match state_error {
                Some(err) => format!("{reason}. Watchdog state is unavailable: {err}"),
                None => reason,
            };
            let progress = Progress {
                stage: Stage::CantJudge,
                detail: Some(detail),
                window_ends_at: None,
            };
            (Some(paused), Some(err), progress)
        }
    };
    Ok(Status {
        schema_version: STATUS_SCHEMA,
        paused,
        pause_error,
        deploy_version: state.deploy.as_ref().map(|d| d.version.clone()),
        stage: progress.stage,
        stage_detail: progress.detail,
        window_ends_at: progress.window_ends_at,
        last_alert: state.last_alert,
        last_good: state.last_good,
        pin: state.pin,
    })
}

#[must_use]
pub fn render(status: &Status) -> String {
    let paused = if status.pause_error.is_some() {
        "unknown (work held)".into()
    } else {
        status.paused.as_ref().map_or_else(
            || "running".into(),
            |p| {
                format!(
                    "paused by {} since {}{}",
                    p.by,
                    utc(p.at),
                    p.reason
                        .as_ref()
                        .map_or_else(String::new, |r| format!(" ({r})"))
                )
            },
        )
    };
    let stage = match (status.stage, &status.stage_detail, status.window_ends_at) {
        (Stage::InWindow, _, Some(end)) => format!("in health window until {}", utc(end)),
        (stage, Some(detail), _) => format!("{}: {detail}", stage_text(stage)),
        (stage, None, _) => stage_text(stage).into(),
    };
    let pin = status.pin.as_ref().map_or_else(
        || "none".into(),
        |p| format!("{} after rejecting {} at {}", p.good, p.rejected, utc(p.at)),
    );
    [
        format!("kill switch: {paused}"),
        format!(
            "version:     {}",
            status.deploy_version.as_deref().unwrap_or("unknown")
        ),
        format!("stage:       {stage}"),
        format!(
            "last alert:  {}",
            status.last_alert.as_ref().map_or_else(
                || "none".into(),
                |noted| format!(
                    "{} at {}: {}",
                    noted.alert.event.name(),
                    utc(noted.at),
                    noted.alert.message
                )
            )
        ),
        format!(
            "last good:   {}",
            status.last_good.as_deref().unwrap_or("none")
        ),
        format!("pin:         {pin}"),
    ]
    .iter()
    .map(|line| contract::printable(line))
    .collect::<Vec<_>>()
    .join("\n")
}

const fn stage_text(stage: Stage) -> &'static str {
    match stage {
        Stage::NoDeploy => "no deploy observed yet",
        Stage::AwaitingSelfcheck => "awaiting the self-check",
        Stage::InWindow => "in health window",
        Stage::Passed => "passed",
        Stage::RollingBack => "rolling back",
        Stage::RolledBack => "rolled back",
        Stage::RollbackFailed => "rollback failed",
        Stage::RollbackWithheld => "rollback requires approval",
        Stage::Pinned => "pinned after a rollback",
        Stage::PinnedFailure => "failing while pinned",
        Stage::CantJudge => "can't judge",
    }
}

fn run_all(config: &Config, commands: &[Vec<String>], head: String) -> Outcomes {
    let results: Vec<(String, bool)> = commands
        .iter()
        .map(|argv| {
            let shown = argv.join(" ");
            match runner::run(argv, None, config.command_timeout()) {
                Ok(out) if out.code == Some(0) => (format!("ran {shown}"), true),
                Ok(out) => (
                    format!(
                        "FAILED {shown}: {} {}",
                        contract::exit_text(out.code),
                        contract::clip(out.stderr.trim(), 500)
                    ),
                    false,
                ),
                Err(err) => (format!("FAILED {shown}: {err}"), false),
            }
        })
        .collect();
    Outcomes {
        failed: results.iter().any(|(_, ok)| !ok),
        took_effect: results.iter().any(|(_, ok)| *ok),
        lines: std::iter::once(head)
            .chain(results.into_iter().map(|(line, _)| line))
            .collect(),
    }
}
