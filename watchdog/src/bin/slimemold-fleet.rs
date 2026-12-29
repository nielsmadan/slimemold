use std::env;
use std::path::Path;
use std::process::ExitCode;
use std::time::Duration;

use watchdog::fleet::{self, Done, Site, Stop};
use watchdog::{contract, killswitch, timefmt};

const POLICY: &str = "/etc/slimemold/clock.toml";
const LOCK_WAIT: Duration = Duration::from_secs(10);
const PARTIAL: u8 = 3;

const USAGE: &str = "usage: slimemold-fleet <command>

commands:
  stop [--until-boot] [REASON]  pause starts and have the clock ask the sessions on
                                its recipient list to save and exit
  start                         lift the pause; the clock starts the fleet again
  boot                          lift a pause set with --until-boot before this boot;
                                for a job that runs once at startup
  check                         check the policy and the marker's directory; changes nothing

Run it as root. The pause marker's path is pause_marker in /etc/slimemold/clock.toml.

exit status: 0 done, also when nothing had to change; 1 refused or failed, nothing was changed; 2 usage error;
3 the change took effect, but the operation could not complete.";

#[derive(Debug, PartialEq, Eq)]
enum Command {
    Stop {
        until_boot: bool,
        reason: Option<String>,
    },
    Start,
    Boot,
    Check,
    Help,
}

fn parse_args(args: &[&str]) -> Option<Command> {
    let stop = |until_boot, reason: Option<&str>| {
        reason
            .is_none_or(|text| !text.starts_with('-'))
            .then(|| Command::Stop {
                until_boot,
                reason: reason.filter(|text| !text.is_empty()).map(String::from),
            })
    };
    match args {
        ["stop"] => stop(false, None),
        ["stop", "--until-boot"] => stop(true, None),
        ["stop", "--until-boot", reason] => stop(true, Some(reason)),
        ["stop", reason] => stop(false, Some(reason)),
        ["start"] => Some(Command::Start),
        ["boot"] => Some(Command::Boot),
        ["check"] => Some(Command::Check),
        ["-h" | "--help"] => Some(Command::Help),
        _ => None,
    }
}

fn run(command: Command, site: &Site, now: i64) -> Result<Done, String> {
    match command {
        Command::Stop { until_boot, reason } => {
            let stop = Stop {
                by: killswitch::who(),
                at: now,
                id: fleet::fresh_id()?,
                reason,
                until_boot,
            };
            fleet::stop(site, &stop)
        }
        Command::Start => fleet::start(site),
        Command::Boot => fleet::boot(site, fleet::system_boot),
        Command::Check => fleet::check(site, Path::new("/")),
        Command::Help => Ok(Done {
            text: USAGE.into(),
            complete: true,
        }),
    }
}

fn main() -> ExitCode {
    let given: Option<Vec<String>> = env::args_os()
        .skip(1)
        .map(|arg| arg.into_string().ok())
        .collect();
    let parsed =
        given.and_then(|args| parse_args(&args.iter().map(String::as_str).collect::<Vec<_>>()));
    let Some(command) = parsed else {
        eprintln!("{USAGE}");
        return ExitCode::from(2);
    };
    if command != Command::Help && !rustix::process::geteuid().is_root() {
        eprintln!("slimemold-fleet: run it as root, for example through sudo");
        return ExitCode::FAILURE;
    }
    let now = timefmt::now();
    let stamp = if command == Command::Boot {
        format!("{} ", timefmt::utc(now))
    } else {
        String::new()
    };
    let site = Site {
        policy: Path::new(POLICY),
        owner: 0,
        lock_wait: LOCK_WAIT,
    };
    match run(command, &site, now) {
        Ok(done) => {
            for line in done.text.lines() {
                println!("{stamp}{}", contract::printable(line));
            }
            ExitCode::from(if done.complete { 0 } else { PARTIAL })
        }
        Err(err) => {
            eprintln!("{stamp}slimemold-fleet: {}", contract::printable(&err));
            ExitCode::FAILURE
        }
    }
}
