use serde::Serialize;

use crate::config::Config;
use crate::contract::{self, Pause};
use crate::runner;
use crate::store::{self, Store};
use crate::timefmt::utc;
use crate::verdict::{self, Pin, RecordedAlert, Stage, State, Window};

pub const STATUS_SCHEMA: u64 = 1;

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Status {
    pub schema_version: u64,
    pub paused: Option<Pause>,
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

pub fn pause(
    config: &Config,
    who: &str,
    reason: Option<String>,
    now: i64,
) -> Result<Outcomes, String> {
    let (head, marked) = if let Ok(Some(existing)) = store::read_marker(&config.pause_marker, now) {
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
    } else {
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
    };
    let outcomes = run_all(config, &config.commands.pause, head);
    Ok(Outcomes {
        failed: outcomes.failed || !marked,
        took_effect: outcomes.took_effect || marked,
        ..outcomes
    })
}

pub fn resume(config: &Config, now: i64) -> Result<Outcomes, String> {
    if store::read_marker(&config.pause_marker, now)?.is_none() {
        return Ok(Outcomes {
            lines: vec!["not paused".into()],
            failed: false,
            took_effect: false,
        });
    }
    store::remove_marker(&config.pause_marker)?;
    Ok(Outcomes {
        took_effect: true,
        ..run_all(config, &config.commands.resume, "resumed".into())
    })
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
    let marker = store::read_marker(&config.pause_marker, now).unwrap_or_else(|err| {
        Some(Pause {
            by: "unknown".into(),
            at: now,
            reason: Some(format!(
                "the pause marker cannot be checked, which Slime Mold treats as paused: {err}"
            )),
        })
    });
    let state = Store::new(&config.state_dir).read()?;
    Ok(describe(&state, marker, &config.window(), now))
}

fn describe(state: &State, marker: Option<Pause>, window: &Window, now: i64) -> Status {
    let observed = verdict::observe_pause(state, marker.as_ref(), now);
    let progress = verdict::progress(&observed, window, now);
    Status {
        schema_version: STATUS_SCHEMA,
        paused: marker,
        deploy_version: state.deploy.as_ref().map(|d| d.version.clone()),
        stage: progress.stage,
        stage_detail: progress.detail,
        window_ends_at: progress.window_ends_at,
        last_alert: state.last_alert.clone(),
        last_good: state.last_good.clone(),
        pin: state.pin.clone(),
    }
}

#[must_use]
pub fn render(status: &Status) -> String {
    let paused = status.paused.as_ref().map_or_else(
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
    );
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
        Stage::RollbackDue => "rollback due at the next poll",
        Stage::RollingBack => "rolling back",
        Stage::RolledBack => "rolled back",
        Stage::RollbackFailed => "rollback failed",
        Stage::RollbackWithheld => "rollback withheld while paused",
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
