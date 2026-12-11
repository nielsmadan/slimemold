use std::fs::{self, OpenOptions};
use std::io::Read;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::time::Duration;

use rustix::fs::OFlags;
use serde::Deserialize;

use crate::contract;
use crate::verdict::{RECORD_LIMIT, Window};

const VERSION_PLACEHOLDER: &str = "{version}";

#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Config {
    pub state_dir: PathBuf,
    pub clock_policy: PathBuf,
    #[serde(skip)]
    pub pause_marker: PathBuf,
    #[serde(default = "default_poll_interval")]
    pub poll_interval_secs: u64,
    #[serde(default = "default_command_timeout")]
    pub command_timeout_secs: u64,
    #[serde(default = "default_selfcheck_deadline")]
    pub selfcheck_deadline_secs: u64,
    #[serde(default = "default_rollback_timeout")]
    pub rollback_timeout_secs: u64,
    #[serde(default = "default_window")]
    pub window_secs: u64,
    #[serde(default = "default_threshold")]
    pub failed_runs_for_rollback: usize,
    #[serde(default = "default_threshold")]
    pub missed_slots_for_rollback: usize,
    pub commands: Commands,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Commands {
    pub version: Vec<String>,
    pub health: Vec<String>,
    pub selfcheck: Vec<String>,
    pub rollback: Vec<String>,
    #[serde(default)]
    pub alert: Option<Vec<String>>,
    #[serde(default)]
    pub pause: Vec<Vec<String>>,
    #[serde(default)]
    pub resume: Vec<Vec<String>>,
}

const fn default_poll_interval() -> u64 {
    300
}

const fn default_command_timeout() -> u64 {
    120
}

const fn default_selfcheck_deadline() -> u64 {
    300
}

const fn default_rollback_timeout() -> u64 {
    900
}

const fn default_window() -> u64 {
    86_400
}

const fn default_threshold() -> usize {
    1
}

impl Config {
    #[must_use]
    pub const fn window(&self) -> Window {
        Window {
            window_secs: self.window_secs,
            failed_runs_for_rollback: self.failed_runs_for_rollback,
            missed_slots_for_rollback: self.missed_slots_for_rollback,
        }
    }

    #[must_use]
    pub const fn command_timeout(&self) -> Duration {
        Duration::from_secs(self.command_timeout_secs)
    }

    #[must_use]
    pub const fn selfcheck_timeout(&self) -> Duration {
        Duration::from_secs(self.selfcheck_deadline_secs)
    }

    #[must_use]
    pub const fn rollback_timeout(&self) -> Duration {
        Duration::from_secs(self.rollback_timeout_secs)
    }

    #[must_use]
    pub const fn poll_interval(&self) -> Duration {
        Duration::from_secs(self.poll_interval_secs)
    }
}

pub fn parse(text: &str) -> Result<Config, String> {
    let config: Config = toml::from_str(text).map_err(|err| err.to_string())?;
    validate(&config)?;
    Ok(config)
}

pub fn load(path: &Path) -> Result<Config, String> {
    load_as(path, rustix::process::geteuid().as_raw())
}

fn load_as(path: &Path, uid: u32) -> Result<Config, String> {
    let text = secure_read(path, uid)?;
    let config = parse(&text).map_err(|err| format!("{}: {err}", path.display()))?;
    let policy = secure_read(&config.clock_policy, uid)?;
    let pause_marker = pause_marker_from(&policy)
        .map_err(|err| format!("{}: {err}", config.clock_policy.display()))?;
    Ok(Config {
        pause_marker,
        ..config
    })
}

fn pause_marker_from(policy: &str) -> Result<PathBuf, String> {
    let table: toml::Table = toml::from_str(policy).map_err(|err| err.to_string())?;
    let marker = table
        .get("pause_marker")
        .and_then(toml::Value::as_str)
        .map(PathBuf::from)
        .ok_or("pause_marker: expected a path string")?;
    if !marker.is_absolute() || marker.parent().is_none_or(|dir| dir.as_os_str().is_empty()) {
        return Err(format!(
            "pause_marker: expected an absolute file path, got {}",
            marker.display()
        ));
    }
    Ok(marker)
}

fn secure_read(path: &Path, uid: u32) -> Result<String, String> {
    let fail = |err: std::io::Error| format!("{}: {err}", path.display());
    let mut file = OpenOptions::new()
        .read(true)
        .custom_flags(OFlags::NOFOLLOW.bits().cast_signed())
        .open(path)
        .map_err(|err| {
            if err.raw_os_error() == Some(rustix::io::Errno::LOOP.raw_os_error()) {
                format!("{}: a symlink, which the watchdog refuses", path.display())
            } else {
                fail(err)
            }
        })?;
    let meta = file.metadata().map_err(fail)?;
    if !meta.is_file() {
        return Err(format!("{}: not a regular file", path.display()));
    }
    trusted(path, &meta, uid)?;
    let dir = path
        .parent()
        .map(|dir| {
            if dir.as_os_str().is_empty() {
                Path::new(".")
            } else {
                dir
            }
        })
        .ok_or_else(|| format!("{}: no directory", path.display()))?;
    trusted(dir, &fs::metadata(dir).map_err(fail)?, uid)?;
    let mut text = String::new();
    file.read_to_string(&mut text).map_err(fail)?;
    Ok(text)
}

fn trusted(path: &Path, meta: &fs::Metadata, uid: u32) -> Result<(), String> {
    let owner = meta.uid();
    if owner != 0 && owner != uid {
        return Err(format!(
            "{}: must be owned by root or the watchdog's own user",
            path.display()
        ));
    }
    if meta.mode() & 0o022 != 0 {
        return Err(format!(
            "{}: must not be writable by group or others",
            path.display()
        ));
    }
    Ok(())
}

#[must_use]
pub fn rollback_argv(template: &[String], version: &str) -> Vec<String> {
    template
        .iter()
        .map(|arg| arg.replace(VERSION_PLACEHOLDER, &contract::install_name(version)))
        .collect()
}

fn validate(config: &Config) -> Result<(), String> {
    for (path, key) in [
        (&config.state_dir, "state_dir"),
        (&config.clock_policy, "clock_policy"),
    ] {
        if !path.is_absolute() {
            return Err(format!("{key}: expected an absolute path"));
        }
    }
    let durations = [
        ("poll_interval_secs", config.poll_interval_secs),
        ("command_timeout_secs", config.command_timeout_secs),
        ("selfcheck_deadline_secs", config.selfcheck_deadline_secs),
        ("rollback_timeout_secs", config.rollback_timeout_secs),
        ("window_secs", config.window_secs),
    ];
    if let Some((key, _)) = durations.iter().find(|(_, secs)| *secs == 0) {
        return Err(format!("{key}: must be positive"));
    }
    let thresholds = [
        ("failed_runs_for_rollback", config.failed_runs_for_rollback),
        (
            "missed_slots_for_rollback",
            config.missed_slots_for_rollback,
        ),
    ];
    if let Some((key, _)) = thresholds
        .iter()
        .find(|(_, count)| !(1..=RECORD_LIMIT).contains(count))
    {
        return Err(format!("{key}: must be between 1 and {RECORD_LIMIT}"));
    }
    let commands = &config.commands;
    let single = [
        ("version", &commands.version),
        ("health", &commands.health),
        ("selfcheck", &commands.selfcheck),
        ("rollback", &commands.rollback),
    ];
    let optional = commands.alert.iter().map(|argv| ("alert", argv));
    let lists = [("pause", &commands.pause), ("resume", &commands.resume)];
    let listed = lists
        .iter()
        .flat_map(|(key, argvs)| argvs.iter().map(move |argv| (*key, argv)));
    for (key, argv) in single.into_iter().chain(optional).chain(listed) {
        check_argv(key, argv)?;
    }
    if !commands
        .rollback
        .iter()
        .any(|arg| arg.contains(VERSION_PLACEHOLDER))
    {
        return Err(format!(
            "commands.rollback: must pass the target as {VERSION_PLACEHOLDER}"
        ));
    }
    Ok(())
}

fn check_argv(key: &str, argv: &[String]) -> Result<(), String> {
    match argv.first() {
        None => Err(format!("commands.{key}: expected a non-empty argv list")),
        Some(program) if !Path::new(program).is_absolute() => Err(format!(
            "commands.{key}: the program must be an absolute path, got {program:?}"
        )),
        Some(_) => Ok(()),
    }
}

#[cfg(test)]
mod tests {
    use std::os::unix::fs::PermissionsExt;

    use super::*;

    const MINIMAL: &str = r#"
state_dir = "/var/db/watchdog"
clock_policy = "/etc/slimemold/clock.toml"

[commands]
version = ["/opt/bin/slimemold", "--version"]
health = ["/opt/bin/slimemold", "health", "--json"]
selfcheck = ["/opt/bin/slimemold", "selfcheck", "--json"]
rollback = ["/opt/rc/bin/studio-tool", "activate", "slimemold", "{version}"]
"#;

    fn write(dir: &Path, name: &str, text: &str, mode: u32) -> PathBuf {
        let path = dir.join(name);
        fs::write(&path, text).unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(mode)).unwrap();
        path
    }

    const POLICY: &str = "clock_recipients = []\npause_marker = \"/var/db/watchdog/paused\"\n";

    fn installed(config_mode: u32, policy_mode: u32) -> Result<Config, String> {
        let dir = tempfile::tempdir().unwrap();
        let policy = write(dir.path(), "clock.toml", POLICY, policy_mode);
        let text = MINIMAL.replace("/etc/slimemold/clock.toml", &policy.display().to_string());
        load(&write(dir.path(), "config.toml", &text, config_mode))
    }

    fn own_uid() -> u32 {
        rustix::process::geteuid().as_raw()
    }

    #[test]
    fn the_pause_marker_comes_from_the_clock_policy() {
        assert_eq!(
            installed(0o644, 0o644).unwrap().pause_marker,
            PathBuf::from("/var/db/watchdog/paused")
        );
    }

    #[test]
    fn a_config_writable_by_others_is_refused() {
        for mode in [0o664, 0o646] {
            let err = installed(mode, 0o644).unwrap_err();
            assert!(
                err.ends_with("config.toml: must not be writable by group or others"),
                "{err}"
            );
        }
        let err = installed(0o644, 0o666).unwrap_err();
        assert!(err.contains("clock.toml: must not be writable"), "{err}");
    }

    #[test]
    fn a_config_in_a_directory_writable_by_others_is_refused() {
        let dir = tempfile::tempdir().unwrap();
        fs::set_permissions(dir.path(), fs::Permissions::from_mode(0o777)).unwrap();
        let err = load(&write(dir.path(), "config.toml", MINIMAL, 0o644)).unwrap_err();
        assert_eq!(
            err,
            format!(
                "{}: must not be writable by group or others",
                dir.path().display()
            )
        );
    }

    #[test]
    fn a_config_owned_by_another_user_is_refused() {
        let dir = tempfile::tempdir().unwrap();
        let path = write(dir.path(), "config.toml", MINIMAL, 0o644);
        let err = load_as(&path, own_uid() + 1).unwrap_err();
        assert_eq!(
            err,
            format!(
                "{}: must be owned by root or the watchdog's own user",
                path.display()
            )
        );
    }

    #[test]
    fn a_symlinked_config_or_policy_is_refused() {
        let dir = tempfile::tempdir().unwrap();
        let policy = write(dir.path(), "real-clock.toml", POLICY, 0o644);
        let policy_link = dir.path().join("clock.toml");
        std::os::unix::fs::symlink(&policy, &policy_link).unwrap();
        let text = MINIMAL.replace(
            "/etc/slimemold/clock.toml",
            &policy_link.display().to_string(),
        );
        let real = write(dir.path(), "real.toml", &text, 0o644);
        let link = dir.path().join("config.toml");
        std::os::unix::fs::symlink(&real, &link).unwrap();
        for (path, refused) in [(&link, &link), (&real, &policy_link)] {
            let err = load(path).unwrap_err();
            assert!(
                err == format!(
                    "{}: a symlink, which the watchdog refuses",
                    refused.display()
                ),
                "{err}"
            );
        }
    }

    #[test]
    fn a_missing_config_names_its_path() {
        let err = load(Path::new("/nonexistent/watchdog.toml")).unwrap_err();
        assert!(err.starts_with("/nonexistent/watchdog.toml:"), "{err}");
    }

    #[test]
    fn the_policy_must_name_an_absolute_marker() {
        assert_eq!(
            pause_marker_from("clock_recipients = []").unwrap_err(),
            "pause_marker: expected a path string"
        );
        assert_eq!(
            pause_marker_from("pause_marker = \"paused\"").unwrap_err(),
            "pause_marker: expected an absolute file path, got paused"
        );
    }

    #[test]
    fn the_self_check_runs_for_its_own_deadline() {
        let config = parse(&format!("command_timeout_secs = 60\n{MINIMAL}")).unwrap();
        assert_eq!(config.selfcheck_timeout(), Duration::from_secs(300));
    }

    #[test]
    fn rollback_needs_the_version_placeholder() {
        let text = MINIMAL.replace(r#""{version}""#, r#""0.1.0""#);
        assert!(parse(&text).unwrap_err().contains("{version}"));
    }

    #[test]
    fn programs_must_be_absolute() {
        let text = MINIMAL.replace(
            r#"["/opt/bin/slimemold", "--version"]"#,
            r#"["slimemold", "--version"]"#,
        );
        assert!(parse(&text).unwrap_err().contains("commands.version"));
    }

    #[test]
    fn paths_must_be_absolute_and_durations_positive() {
        let relative = MINIMAL.replace("\"/var/db/watchdog\"", "\"var/db\"");
        assert_eq!(
            parse(&relative).unwrap_err(),
            "state_dir: expected an absolute path"
        );
        let zero = format!("window_secs = 0\n{MINIMAL}");
        assert_eq!(parse(&zero).unwrap_err(), "window_secs: must be positive");
        let never = format!("missed_slots_for_rollback = 0\n{MINIMAL}");
        assert_eq!(
            parse(&never).unwrap_err(),
            "missed_slots_for_rollback: must be between 1 and 100"
        );
        let unreachable = format!("failed_runs_for_rollback = 101\n{MINIMAL}");
        assert_eq!(
            parse(&unreachable).unwrap_err(),
            "failed_runs_for_rollback: must be between 1 and 100"
        );
    }

    #[test]
    fn a_shell_string_is_refused() {
        let text = MINIMAL.replace(
            r#"["/opt/bin/slimemold", "--version"]"#,
            r#""/opt/bin/slimemold --version""#,
        );
        let err = parse(&text).unwrap_err();
        assert!(err.contains("invalid type: string"), "{err}");
    }

    #[test]
    fn unknown_keys_are_refused() {
        assert!(
            parse(&format!("extra = 1\n{MINIMAL}"))
                .unwrap_err()
                .contains("extra")
        );
    }

    #[test]
    fn rollback_argv_substitutes_the_target() {
        let template: Vec<String> = ["/bin/tool", "install", "slimemold", "{version}"]
            .map(String::from)
            .into();
        assert_eq!(rollback_argv(&template, "0.3.1")[3], "0.3.1");
        assert_eq!(
            rollback_argv(&template, "0.3.1+af23184a7120")[3],
            "main-af23184a7120"
        );
    }

    #[test]
    fn the_example_config_parses() {
        let config = parse(include_str!("../config.example.toml")).unwrap();
        let argv = rollback_argv(&config.commands.rollback, "0.3.1");
        assert_eq!(argv[argv.len() - 3..], ["activate", "slimemold", "0.3.1"]);
        assert_eq!(
            config.clock_policy,
            PathBuf::from("/etc/slimemold/clock.toml")
        );
    }
}
