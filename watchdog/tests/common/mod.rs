#![allow(dead_code)]

use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};

use tempfile::TempDir;
use watchdog::config::{self, Config};

pub(crate) const DEPLOYED: i64 = 1_800_000_000;
pub(crate) const DAY: i64 = 86_400;

const SLIMEMOLD: &str = r#"#!/bin/sh
d="$(dirname "$0")"
v="$(cat "$d/version")"
case "$1" in
  --version) echo "slimemold $v" ;;
  selfcheck) cat "$d/selfcheck-$v.json"; exit "$(cat "$d/selfcheck-$v.code" 2>/dev/null || echo 0)" ;;
  health) cat "$d/health-$v.json"; exit "$(cat "$d/health-$v.code" 2>/dev/null || echo 0)" ;;
  *) exit 64 ;;
esac
"#;

const ROLLBACK: &str = r#"#!/bin/sh
d="$(dirname "$0")"
echo "$*" >> "$d/rollbacks.log"
[ -f "$d/rollback.fail" ] && exit 1
echo "$3" > "$d/version"
"#;

const ALERT: &str = r#"#!/bin/sh
d="$(dirname "$0")"
cat >> "$d/alerts.log"
echo >> "$d/alerts.log"
"#;

const RECORD: &str = r#"#!/bin/sh
d="$(dirname "$0")"
echo "$*" >> "$d/killswitch.log"
[ "$1" != fail ]
"#;

pub(crate) struct Fake {
    pub dir: TempDir,
}

impl Fake {
    pub(crate) fn new(version: &str) -> Self {
        let fake = Self {
            dir: tempfile::tempdir().unwrap(),
        };
        for (name, body) in [
            ("slimemold", SLIMEMOLD),
            ("rollback", ROLLBACK),
            ("alert", ALERT),
            ("record", RECORD),
        ] {
            let path = fake.path(name);
            fs::write(&path, body).unwrap();
            fs::set_permissions(&path, fs::Permissions::from_mode(0o755)).unwrap();
        }
        fake.set_version(version);
        fake
    }

    pub(crate) fn path(&self, name: &str) -> PathBuf {
        self.dir.path().join(name)
    }

    pub(crate) fn set_version(&self, version: &str) {
        fs::write(self.path("version"), format!("{version}\n")).unwrap();
    }

    pub(crate) fn version(&self) -> String {
        fs::read_to_string(self.path("version"))
            .unwrap()
            .trim()
            .to_string()
    }

    pub(crate) fn selfcheck(&self, version: &str, fixture_name: &str, code: i32) {
        let text = fixture(fixture_name).replace("0.2.0", version);
        fs::write(self.path(&format!("selfcheck-{version}.json")), text).unwrap();
        fs::write(
            self.path(&format!("selfcheck-{version}.code")),
            code.to_string(),
        )
        .unwrap();
    }

    pub(crate) fn health_code(&self, version: &str, code: i32) {
        fs::write(
            self.path(&format!("health-{version}.code")),
            code.to_string(),
        )
        .unwrap();
    }

    pub(crate) fn health(&self, version: &str, fixture_name: &str, shift: i64) {
        let text = shift_times(&fixture(fixture_name), shift).replace(
            &format!("\"version\": \"{}\"", fixture_version(fixture_name)),
            &format!("\"version\": \"{version}\""),
        );
        fs::write(self.path(&format!("health-{version}.json")), text).unwrap();
    }

    pub(crate) fn log(&self, name: &str) -> String {
        fs::read_to_string(self.path(name)).unwrap_or_default()
    }

    pub(crate) fn config_text(&self, extra: &str) -> String {
        let p = |name: &str| self.path(name).display().to_string();
        format!(
            r#"state_dir = "{state}"
clock_policy = "{policy}"
command_timeout_secs = 10
{extra}

[commands]
version = ["{slimemold}", "--version"]
health = ["{slimemold}", "health", "--json"]
selfcheck = ["{slimemold}", "selfcheck", "--json"]
rollback = ["{rollback}", "install", "slimemold", "{{version}}"]
alert = ["{alert}"]
pause = [["{record}", "pause"]]
resume = [["{record}", "resume"]]
"#,
            state = p("state"),
            policy = p("clock.toml"),
            slimemold = p("slimemold"),
            rollback = p("rollback"),
            alert = p("alert"),
            record = p("record"),
        )
    }

    pub(crate) fn config(&self) -> Config {
        self.config_with("")
    }

    pub(crate) fn config_with(&self, extra: &str) -> Config {
        self.load(&self.config_text(extra))
    }

    pub(crate) fn load(&self, text: &str) -> Config {
        fs::create_dir_all(self.path("marker")).unwrap();
        let policy = format!("pause_marker = \"{}\"\n", self.marker().display());
        for (name, body) in [("clock.toml", policy.as_str()), ("config.toml", text)] {
            let path = self.path(name);
            fs::write(&path, body).unwrap();
            fs::set_permissions(&path, fs::Permissions::from_mode(0o644)).unwrap();
        }
        config::load(&self.path("config.toml")).unwrap()
    }

    pub(crate) fn write_script(&self, name: &str, body: &str) -> PathBuf {
        let path = self.path(name);
        fs::write(&path, body).unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o755)).unwrap();
        path
    }

    pub(crate) fn marker(&self) -> PathBuf {
        self.path("marker/paused")
    }
}

pub(crate) fn state(fake: &Fake) -> watchdog::verdict::State {
    watchdog::store::Store::new(&fake.path("state"))
        .read()
        .unwrap()
}

pub(crate) fn fixture(name: &str) -> String {
    let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures");
    fs::read_to_string(dir.join(format!("{name}.json"))).unwrap()
}

fn fixture_version(name: &str) -> &'static str {
    if fixture(name).contains("\"version\": \"0.1.0\"") {
        "0.1.0"
    } else {
        "0.2.0"
    }
}

fn shift_times(text: &str, shift: i64) -> String {
    let mut value: serde_json::Value = serde_json::from_str(text).unwrap();
    shift_value(&mut value, shift);
    serde_json::to_string_pretty(&value).unwrap()
}

fn shift_value(value: &mut serde_json::Value, shift: i64) {
    match value {
        serde_json::Value::Number(n) if n.as_i64().is_some_and(|v| v > 1_000_000_000) => {
            *value = (n.as_i64().unwrap() + shift).into();
        }
        serde_json::Value::Array(items) => items.iter_mut().for_each(|v| shift_value(v, shift)),
        serde_json::Value::Object(map) => map.values_mut().for_each(|v| shift_value(v, shift)),
        _ => {}
    }
}
