use std::thread;

use serde_json::json;

use crate::config::{self, Config};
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
                if let Some(failure) = error_alert(last_error.as_deref(), &err) {
                    for line in alert(config, &failure, now) {
                        log(now, &line);
                    }
                }
                last_error = Some(err);
            }
        }
        thread::sleep(config.poll_interval());
    }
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
            let gathered = verdict::observe_pause(
                &gather(config, &observed, &version, now),
                store::read_marker(&config.pause_marker, now)?.as_ref(),
                now,
            );
            let verdict = verdict::decide(&gathered, &config.window(), now);
            let (settled, actions) = verdict::settle(&gathered, &verdict, now);
            (settled, verdict, actions, log)
        }
        Err(reason) => {
            let (settled, actions) = verdict::unreadable_version(&paused, &reason, now);
            let verdict = Verdict::CantJudge {
                reason: format!("cannot read the installed version: {reason}"),
            };
            (settled, verdict, actions, vec![])
        }
    };
    save(&locked, &locked.state, &state)?;
    let mut current = state;
    for action in recovery.iter().chain(&actions) {
        let (next, lines) = perform(config, action, &current, now);
        save(&locked, &current, &next)?;
        log.extend(lines);
        current = next;
    }
    Ok(Report { verdict, log })
}

fn save(locked: &Locked, before: &State, after: &State) -> Result<(), String> {
    if before == after {
        return Ok(());
    }
    locked.save(after)
}

fn gather(config: &Config, state: &State, version: &str, now: i64) -> State {
    let checked = if verdict::needs_selfcheck(state) {
        verdict::record_selfcheck(state, selfcheck(config, version))
    } else {
        state.clone()
    };
    if verdict::needs_health(&checked) {
        verdict::record_health(&checked, &health(config), &config.window(), now)
    } else {
        checked
    }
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

fn perform(config: &Config, action: &Action, state: &State, now: i64) -> (State, Vec<String>) {
    match action {
        Action::Info { message } => (state.clone(), vec![message.clone()]),
        Action::Alert(alert_) => (state.clone(), alert(config, alert_, now)),
        Action::RollBack { from, to } => {
            let argv = config::rollback_argv(&config.commands.rollback, to);
            let result = match runner::run(&argv, None, config.rollback_timeout()) {
                Ok(out) if out.code == Some(0) => Ok(()),
                Ok(out) => Err(format!(
                    "{}: {}",
                    contract::exit_text(out.code),
                    contract::clip(out.stderr.trim(), 500)
                )),
                Err(err) => Err(format!("did not run: {err}")),
            };
            let (after, actions) = verdict::after_rollback(state, from, to, result, now);
            let lines = actions
                .iter()
                .flat_map(|action| match action {
                    Action::Alert(alert_) => alert(config, alert_, now),
                    _ => vec![],
                })
                .collect();
            (after, lines)
        }
    }
}

fn alert(config: &Config, alert: &Alert, now: i64) -> Vec<String> {
    let line = format!("ALERT {}: {}", alert.event.name(), alert.message);
    let Some(argv) = &config.commands.alert else {
        return vec![line];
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
    match runner::run(argv, Some(&payload), config.command_timeout()) {
        Ok(out) if out.code == Some(0) => vec![line],
        Ok(out) => vec![
            line,
            format!(
                "alert command failed ({}): {}",
                contract::exit_text(out.code),
                contract::clip(out.stderr.trim(), 500)
            ),
        ],
        Err(err) => vec![line, format!("alert command failed: {err}")],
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
