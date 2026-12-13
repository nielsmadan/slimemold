use serde::de::DeserializeOwned;
use serde::{Deserialize, Serialize};

pub const HEALTH_SCHEMA: u64 = 1;
pub const SELFCHECK_SCHEMA: u64 = 1;

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Health {
    pub version: String,
    pub generated_at: i64,
    #[serde(default)]
    pub status: Option<HealthStatus>,
    pub jobs: Vec<Job>,
    #[serde(default)]
    pub restart_misses: Option<Vec<RestartMiss>>,
}

#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
pub struct RestartMiss {
    pub agent: String,
    pub due_at: i64,
    pub deadline_at: i64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum HealthStatus {
    Ok,
    Error,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
pub struct HealthError {
    pub version: String,
    pub generated_at: i64,
    pub status: HealthStatus,
    pub error: HealthProblem,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
pub struct HealthProblem {
    pub code: String,
    pub message: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Job {
    pub name: String,
    #[serde(default)]
    pub expected_interval_secs: Option<u64>,
    #[serde(default)]
    pub last_run_at: Option<i64>,
    #[serde(default)]
    pub last_success_at: Option<i64>,
    #[serde(default)]
    pub last_error: Option<JobError>,
    #[serde(default)]
    pub launchd_last_exit: Option<i64>,
    #[serde(default)]
    pub failed_runs: Vec<FailedRun>,
    #[serde(default)]
    pub missed_slots: Vec<i64>,
    pub healthy: bool,
    #[serde(default)]
    pub reason: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct JobError {
    pub at: i64,
    pub message: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct FailedRun {
    pub started_at: i64,
    pub exit: i64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SelfCheck {
    pub version: String,
    pub generated_at: i64,
    pub checks: Vec<Check>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Check {
    pub name: String,
    pub pass: bool,
    #[serde(default)]
    pub message: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Pause {
    pub by: String,
    pub at: i64,
    pub reason: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Parsed<T> {
    Known(T),
    UnknownSchema(u64),
    Invalid(String),
}

pub fn parse<T: DeserializeOwned>(text: &str, schema: u64) -> Parsed<T> {
    let value: serde_json::Value = match serde_json::from_str(text) {
        Ok(value) => value,
        Err(err) => return Parsed::Invalid(format!("not JSON: {err}")),
    };
    match value
        .get("schema_version")
        .and_then(serde_json::Value::as_u64)
    {
        None => Parsed::Invalid("no integer schema_version".into()),
        Some(found) if found != schema => Parsed::UnknownSchema(found),
        Some(_) => match serde_json::from_value(value) {
            Ok(doc) => Parsed::Known(doc),
            Err(err) => Parsed::Invalid(err.to_string()),
        },
    }
}

#[must_use]
pub fn exit_text(code: Option<i32>) -> String {
    code.map_or_else(
        || "killed by a signal".into(),
        |code| format!("exit {code}"),
    )
}

#[must_use]
pub fn printable(text: &str) -> String {
    text.chars()
        .map(|c| {
            if c.is_control() {
                c.escape_default().to_string()
            } else {
                c.to_string()
            }
        })
        .collect()
}

#[must_use]
pub fn clip(text: &str, limit: usize) -> String {
    match text.char_indices().nth(limit) {
        Some((cut, _)) => format!("{}…", &text[..cut]),
        None => text.to_string(),
    }
}

#[must_use]
pub fn parse_version_line(text: &str) -> Option<String> {
    let mut words = text.lines().next()?.split_whitespace();
    match (words.next(), words.next(), words.next()) {
        (Some("slimemold"), Some(version), None) if Build::parse(version).is_some() => {
            Some(version.to_string())
        }
        _ => None,
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub struct Version(u64, u64, u64);

impl Version {
    #[must_use]
    pub fn parse(text: &str) -> Option<Self> {
        let mut parts = text.split('.').map(|part| {
            let canonical = part == "0" || !part.starts_with('0');
            let digits = !part.is_empty() && canonical && part.bytes().all(|b| b.is_ascii_digit());
            digits.then(|| part.parse::<u64>().ok()).flatten()
        });
        match (parts.next(), parts.next(), parts.next(), parts.next()) {
            (Some(Some(major)), Some(Some(minor)), Some(Some(patch)), None) => {
                Some(Self(major, minor, patch))
            }
            _ => None,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Build {
    pub release: Version,
    pub commit: Option<String>,
}

impl Build {
    #[must_use]
    pub fn parse(text: &str) -> Option<Self> {
        let (release, commit) = match text.split_once('+') {
            Some((release, commit)) => (release, Some(commit)),
            None => (text, None),
        };
        let short_hex = |commit: &str| {
            commit.len() == 12
                && commit
                    .bytes()
                    .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
        };
        if commit.is_some_and(|commit| !short_hex(commit)) {
            return None;
        }
        Some(Self {
            release: Version::parse(release)?,
            commit: commit.map(str::to_string),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unknown_fields_are_ignored() {
        let text = r#"{"schema_version":1,"version":"1.0.0","generated_at":5,"checks":[],"extra":{"x":1}}"#;
        assert_eq!(
            parse::<SelfCheck>(text, 1),
            Parsed::Known(SelfCheck {
                version: "1.0.0".into(),
                generated_at: 5,
                checks: vec![]
            })
        );
    }

    #[test]
    fn another_major_version_is_unknown() {
        let text = r#"{"schema_version":2,"anything":true}"#;
        assert_eq!(parse::<SelfCheck>(text, 1), Parsed::UnknownSchema(2));
    }

    #[test]
    fn a_missing_schema_version_is_invalid() {
        assert!(matches!(
            parse::<SelfCheck>(r#"{"version":"1.0.0"}"#, 1),
            Parsed::Invalid(_)
        ));
        assert!(matches!(
            parse::<SelfCheck>("slimemold", 1),
            Parsed::Invalid(_)
        ));
    }

    #[test]
    fn version_line() {
        assert_eq!(
            parse_version_line("slimemold 0.2.10\n"),
            Some("0.2.10".into())
        );
        assert_eq!(parse_version_line("slimemold 0.2"), None);
        assert_eq!(parse_version_line("other 0.2.0"), None);
        assert_eq!(parse_version_line("slimemold 0.2.0 extra"), None);
        assert_eq!(
            parse_version_line("slimemold 0.2.0+af23184a7120\n"),
            Some("0.2.0+af23184a7120".into())
        );
        assert_eq!(parse_version_line("slimemold 0.2.0+af23184"), None);
    }

    #[test]
    fn a_build_is_a_release_with_an_optional_commit() {
        assert_eq!(
            Build::parse("0.2.0+af23184a7120"),
            Some(Build {
                release: Version(0, 2, 0),
                commit: Some("af23184a7120".into())
            })
        );
        assert_eq!(
            Build::parse("0.2.0"),
            Some(Build {
                release: Version(0, 2, 0),
                commit: None
            })
        );
        for bad in [
            "0.2.0+",
            "0.2.0+af23184a712",
            "0.2.0+af23184a71200",
            "0.2.0+AF23184A7120",
            "0.2.0+af23184a712g",
            "0.2+af23184a7120",
            "0.2.0+af23184a7120+af23184a7120",
            "0.2.0-af23184a7120",
        ] {
            assert_eq!(Build::parse(bad), None, "{bad}");
        }
    }

    #[test]
    fn versions_compare_numerically() {
        assert!(Version::parse("0.10.0") > Version::parse("0.9.9"));
        assert_eq!(Version::parse("1.2"), None);
        assert_eq!(Version::parse("1.2.x"), None);
        assert_eq!(Version::parse("1.+2.3"), None);
        assert_eq!(Version::parse("01.2.3"), None);
        assert_eq!(Version::parse("1.0.10"), Some(Version(1, 0, 10)));
    }

    #[test]
    fn control_characters_are_escaped() {
        assert_eq!(
            printable("ok\n2026 forged\u{1b}]52;c"),
            "ok\\n2026 forged\\u{1b}]52;c"
        );
    }

    #[test]
    fn long_text_is_clipped() {
        assert_eq!(clip("abcdef", 3), "abc…");
        assert_eq!(clip("abc", 3), "abc");
    }
}
