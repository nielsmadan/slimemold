use std::env;
use std::path::PathBuf;
use std::process::ExitCode;

use watchdog::{config, contract, daemon, killswitch, timefmt, verdict};

const DEFAULT_CONFIG: &str = "/etc/watchdog/config.toml";
const PARTIAL: u8 = 3;

const USAGE: &str = "usage: watchdog [--config PATH] <command>

commands:
  run [--once]          judge each slimemold deploy, polling until stopped
  pause [--reason TEXT] stop all autonomous work and withhold rollbacks
  resume                lift the pause
  status [--json]       show the kill switch, the deploy being judged and the pin
  clear-pin             let the watchdog judge versions it rolled back from again

--config defaults to /etc/watchdog/config.toml.

exit status: 0 done; 1 nothing was changed; 2 usage error;
3 the pause or resume took effect, but writing the marker or one of its commands failed.";

#[derive(Debug, PartialEq)]
enum Command {
    Run { once: bool },
    Pause { reason: Option<String> },
    Resume,
    Status { json: bool },
    ClearPin,
}

fn parse_args(args: &[String]) -> Result<(PathBuf, Command), String> {
    let mut config = PathBuf::from(DEFAULT_CONFIG);
    let mut rest = args;
    if let [flag, path, tail @ ..] = rest
        && flag == "--config"
    {
        config = PathBuf::from(path);
        rest = tail;
    }
    let command = match rest
        .iter()
        .map(String::as_str)
        .collect::<Vec<_>>()
        .as_slice()
    {
        ["run"] => Command::Run { once: false },
        ["run", "--once"] => Command::Run { once: true },
        ["pause"] => Command::Pause { reason: None },
        ["pause", "--reason", reason] => Command::Pause {
            reason: Some((*reason).to_string()),
        },
        ["resume"] => Command::Resume,
        ["status"] => Command::Status { json: false },
        ["status", "--json"] => Command::Status { json: true },
        ["clear-pin"] => Command::ClearPin,
        _ => return Err(USAGE.into()),
    };
    Ok((config, command))
}

fn who() -> String {
    ["SUDO_USER", "USER"]
        .iter()
        .find_map(|key| env::var(key).ok().filter(|v| !v.is_empty()))
        .unwrap_or_else(|| "unknown".into())
}

fn main() -> ExitCode {
    let args: Vec<String> = env::args().skip(1).collect();
    if matches!(args.as_slice(), [flag] if flag == "-h" || flag == "--help") {
        println!("{USAGE}");
        return ExitCode::SUCCESS;
    }
    let (path, command) = match parse_args(&args) {
        Ok(parsed) => parsed,
        Err(usage) => {
            eprintln!("{usage}");
            return ExitCode::from(2);
        }
    };
    let config = match config::load(&path) {
        Ok(config) => config,
        Err(err) => {
            eprintln!("watchdog: {err}");
            return ExitCode::FAILURE;
        }
    };
    let now = timefmt::now();
    let result = match command {
        Command::Run { once: false } => daemon::run(&config),
        Command::Run { once: true } => daemon::step(&config, now).map(|report| {
            report.log.iter().for_each(|line| daemon::log(now, line));
            println!(
                "{}",
                contract::printable(&verdict::summary(&report.verdict))
            );
            0
        }),
        Command::Pause { reason } => killswitch::pause(&config, &who(), reason, now)
            .map(|outcomes| print_outcomes(&outcomes)),
        Command::Resume => {
            killswitch::resume(&config, now).map(|outcomes| print_outcomes(&outcomes))
        }
        Command::Status { json } => killswitch::status(&config, now).map(|status| {
            if json {
                println!(
                    "{}",
                    serde_json::to_string_pretty(&status).unwrap_or_default()
                );
            } else {
                println!("{}", killswitch::render(&status));
            }
            0
        }),
        Command::ClearPin => killswitch::clear_pin(&config).map(|message| {
            println!("{message}");
            0
        }),
    };
    match result {
        Ok(code) => ExitCode::from(code),
        Err(err) => {
            eprintln!("watchdog: {err}");
            ExitCode::FAILURE
        }
    }
}

fn print_outcomes(outcomes: &killswitch::Outcomes) -> u8 {
    for line in &outcomes.lines {
        println!("{}", contract::printable(line));
    }
    match (outcomes.failed, outcomes.took_effect) {
        (false, _) => 0,
        (true, true) => PARTIAL,
        (true, false) => 1,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn args(list: &[&str]) -> Vec<String> {
        list.iter().map(std::string::ToString::to_string).collect()
    }

    #[test]
    fn parses_commands() {
        assert_eq!(
            parse_args(&args(&[
                "--config",
                "/tmp/c.toml",
                "pause",
                "--reason",
                "deploy looks off"
            ])),
            Ok((
                PathBuf::from("/tmp/c.toml"),
                Command::Pause {
                    reason: Some("deploy looks off".into())
                }
            ))
        );
        assert_eq!(
            parse_args(&args(&["status", "--json"])),
            Ok((
                PathBuf::from(DEFAULT_CONFIG),
                Command::Status { json: true }
            ))
        );
        assert_eq!(
            parse_args(&args(&["run", "--once"])).map(|p| p.1),
            Ok(Command::Run { once: true })
        );
    }

    #[test]
    fn rejects_unknown_input() {
        assert!(parse_args(&args(&["pause", "--force"])).is_err());
        assert!(parse_args(&args(&[])).is_err());
        assert!(parse_args(&args(&["status", "--config", "/x"])).is_err());
    }
}
