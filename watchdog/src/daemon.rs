use std::thread;

use serde_json::json;

use crate::config::Config;
use crate::contract;
use crate::runner;
use crate::store::{self, Locked, Store};
use crate::timefmt;
use crate::verdict::{
    self, Action, Alert, AlertEvent, HealthResult, SelfCheckResult, State, Verdict,
};

pub const ALERT_SCHEMA: u64 = 1;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Report {
    pub verdict: Verdict,
    pub log: Vec<String>,
}

pub fn run(config: &Config) -> ! {
    let mut last_error = None;
    loop {
        let now = timefmt::now();
        match step(config, now) {
            Ok(report) => {
                last_error = None;
                report.log.iter().for_each(|line| log(now, line));
            }
            Err(err) => {
                log(now, &format!("error: {err}"));
                last_error = report_error(config, last_error.as_deref(), err, now);
            }
        }
        thread::sleep(config.poll_interval());
    }
}

// Returns the error once its alert is delivered, so that an undelivered one is raised again.
pub fn report_error(config: &Config, last: Option<&str>, err: String, now: i64) -> Option<String> {
    let delivered = error_alert(last, &err).is_none_or(|failure| {
        let done = alert(config, &failure, now);
        done.log.iter().for_each(|line| log(now, line));
        done.delivered
    });
    delivered.then_some(err)
}

fn error_alert(last: Option<&str>, err: &str) -> Option<Alert> {
    (last != Some(err)).then(|| Alert {
        event: AlertEvent::CantJudge,
        version: None,
        target: None,
        message: format!("the watchdog cannot work: {err}"),
    })
}

pub fn log(now: i64, line: &str) {
    eprintln!("{} {}", timefmt::utc(now), contract::printable(line));
}

pub fn step(config: &Config, now: i64) -> Result<Report, String> {
    let marker = store::read_marker(&config.pause_marker, now)?;
    let locked = Store::new(&config.state_dir).lock()?;
    let (recovered, recovery) = verdict::recover(&locked.state, now);
    let paused = verdict::observe_pause(&recovered, marker.as_ref(), now);
    let (state, verdict, actions, mut log) = match read_version(config) {
        Ok(version) => {
            let observed = verdict::observe_version(&paused, &version, now);
            let log = if observed.deploy == paused.deploy {
                vec![]
            } else {
                vec![format!("observed slimemold {version}")]
            };
            let gathered = gather(config, &observed, &version, now)?;
            let verdict = verdict::decide(&gathered, &config.window(), now);
            let (settled, actions) = verdict::settle(&gathered, &verdict, now);
            (settled, verdict, actions, log)
        }
        Err(reason) => {
            let marker = store::read_marker(&config.pause_marker, now)?;
            let observed = verdict::observe_pause(&paused, marker.as_ref(), now);
            let (settled, actions) = verdict::unreadable_version(&observed, &reason, now);
            let verdict = Verdict::CantJudge {
                reason: format!("cannot read the installed version: {reason}"),
            };
            (settled, verdict, actions, vec![])
        }
    };
    save(&locked, &locked.state, &state)?;
    let mut reported = state.clone();
    for action in recovery.iter().chain(&actions) {
        let done = perform(config, action, now);
        if !done.delivered {
            reported = verdict::unreported(&reported, action);
        }
        log.extend(done.log);
    }
    save(&locked, &state, &reported)?;
    Ok(Report { verdict, log })
}

fn save(locked: &Locked, before: &State, after: &State) -> Result<(), String> {
    if before == after {
        return Ok(());
    }
    locked.save(after)
}

fn gather(config: &Config, state: &State, version: &str, now: i64) -> Result<State, String> {
    let checked = if verdict::needs_selfcheck(state) {
        verdict::record_selfcheck(state, selfcheck(config, version))
    } else {
        state.clone()
    };
    let sample = verdict::needs_health(&checked).then(|| health(config));
    let marker = store::read_marker(&config.pause_marker, now)?;
    let observed = verdict::observe_pause(&checked, marker.as_ref(), now);
    Ok(match sample {
        Some(result) => verdict::record_health(&observed, &result, &config.window(), now),
        None => observed,
    })
}

fn read_version(config: &Config) -> Result<String, String> {
    let out = runner::run(&config.commands.version, None, config.command_timeout())?;
    match (out.code, contract::parse_version_line(&out.stdout)) {
        (Some(0), Some(version)) => Ok(version),
        (code, _) => Err(format!(
            "{}, output {:?}",
            contract::exit_text(code),
            contract::clip(out.stdout.trim(), 200)
        )),
    }
}

fn selfcheck(config: &Config, version: &str) -> SelfCheckResult {
    match runner::run(&config.commands.selfcheck, None, config.selfcheck_timeout()) {
        Ok(out) => verdict::read_selfcheck(out.code, &out.stdout, version),
        Err(err) => SelfCheckResult::Failed {
            reason: format!("did not run: {err}"),
        },
    }
}

fn health(config: &Config) -> HealthResult {
    match runner::run(&config.commands.health, None, config.command_timeout()) {
        Ok(out) => verdict::read_health(out.code, &out.stdout),
        Err(err) => HealthResult::CantJudge {
            reason: format!("did not run: {err}"),
        },
    }
}

struct Performed {
    log: Vec<String>,
    delivered: bool,
}

fn perform(config: &Config, action: &Action, now: i64) -> Performed {
    match action {
        Action::Info { message } => Performed {
            log: vec![message.clone()],
            delivered: true,
        },
        Action::Alert(raised) | Action::HealthAlert { alert: raised, .. } => {
            alert(config, raised, now)
        }
    }
}

fn alert(config: &Config, alert: &Alert, now: i64) -> Performed {
    let line = format!("ALERT {}: {}", alert.event.name(), alert.message);
    let Some(argv) = &config.commands.alert else {
        return Performed {
            log: vec![line],
            delivered: true,
        };
    };
    let payload = json!({
        "schema_version": ALERT_SCHEMA,
        "event": alert.event,
        "version": alert.version,
        "target": alert.target,
        "message": alert.message,
        "at": now,
    })
    .to_string();
    let failure = match runner::run(argv, Some(&payload), config.command_timeout()) {
        Ok(out) if out.code == Some(0) => None,
        Ok(out) => Some(format!(
            "alert command failed ({}): {}",
            contract::exit_text(out.code),
            contract::clip(out.stderr.trim(), 500)
        )),
        Err(err) => Some(format!("alert command failed: {err}")),
    };
    Performed {
        delivered: failure.is_none(),
        log: std::iter::once(line).chain(failure).collect(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_watchdog_error_alerts_once_until_it_changes() {
        let first = error_alert(None, "state.json: denied").unwrap();
        assert_eq!(
            (first.event, first.version, first.message.as_str()),
            (
                AlertEvent::CantJudge,
                None,
                "the watchdog cannot work: state.json: denied"
            )
        );
        assert_eq!(
            error_alert(Some("state.json: denied"), "state.json: denied"),
            None
        );
        assert!(error_alert(Some("state.json: denied"), "lock: busy").is_some());
    }
}
