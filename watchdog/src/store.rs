use std::fs::{self, File, OpenOptions};
use std::io::{ErrorKind, Write};
use std::os::unix::fs::OpenOptionsExt;
use std::path::{Path, PathBuf};
use std::time::UNIX_EPOCH;

use serde::{Deserialize, Serialize};

use crate::contract::Pause;
use crate::verdict::State;

pub const STATE_SCHEMA: u64 = 1;

pub struct Store {
    dir: PathBuf,
}

pub struct Locked {
    _lock: File,
    path: PathBuf,
    pub(crate) state: State,
}

#[derive(Serialize)]
struct Stored<'a> {
    schema_version: u64,
    #[serde(flatten)]
    state: &'a State,
}

#[derive(Deserialize)]
struct Header {
    schema_version: Option<u64>,
}

impl Store {
    #[must_use]
    pub fn new(dir: &Path) -> Self {
        Self {
            dir: dir.to_path_buf(),
        }
    }

    pub fn lock(&self) -> Result<Locked, String> {
        fs::create_dir_all(&self.dir).map_err(|err| format!("{}: {err}", self.dir.display()))?;
        let lock_path = self.dir.join("lock");
        let lock = OpenOptions::new()
            .create(true)
            .truncate(false)
            .write(true)
            .mode(0o600)
            .open(&lock_path)
            .map_err(|err| format!("{}: {err}", lock_path.display()))?;
        lock.lock()
            .map_err(|err| format!("{}: {err}", lock_path.display()))?;
        let path = self.dir.join("state.json");
        let state = read_state(&path)?;
        Ok(Locked {
            _lock: lock,
            path,
            state,
        })
    }

    pub fn read(&self) -> Result<State, String> {
        read_state(&self.dir.join("state.json"))
    }
}

impl Locked {
    pub fn save(&self, state: &State) -> Result<(), String> {
        let stored = Stored {
            schema_version: STATE_SCHEMA,
            state,
        };
        let text = serde_json::to_string_pretty(&stored).map_err(|err| err.to_string())?;
        write_atomic(&self.path, &text)
    }
}

fn read_state(path: &Path) -> Result<State, String> {
    let fail = |err: String| format!("{}: {err}", path.display());
    let text = match fs::read_to_string(path) {
        Ok(text) => text,
        Err(err) if err.kind() == ErrorKind::NotFound => return Ok(State::default()),
        Err(err) => return Err(fail(err.to_string())),
    };
    let header: Header = serde_json::from_str(&text).map_err(|err| fail(err.to_string()))?;
    match header.schema_version {
        Some(STATE_SCHEMA) => serde_json::from_str(&text).map_err(|err| fail(err.to_string())),
        found => Err(fail(format!(
            "state schema_version {}; this watchdog reads {STATE_SCHEMA}",
            found.map_or_else(|| "missing".into(), |v| v.to_string())
        ))),
    }
}

pub fn read_marker(path: &Path, now: i64) -> Result<Option<Pause>, String> {
    let meta = match path.symlink_metadata() {
        Ok(meta) => meta,
        Err(err) if err.kind() == ErrorKind::NotFound => return Ok(None),
        Err(err) => return Err(format!("{}: {err}", path.display())),
    };
    let unreadable = || Pause {
        by: "unknown".into(),
        at: meta
            .modified()
            .ok()
            .and_then(|at| at.duration_since(UNIX_EPOCH).ok())
            .and_then(|at| i64::try_from(at.as_secs()).ok())
            .unwrap_or(now),
        reason: Some("the pause marker could not be read".into()),
    };
    Ok(Some(
        fs::read_to_string(path)
            .ok()
            .and_then(|text| serde_json::from_str(&text).ok())
            .unwrap_or_else(unreadable),
    ))
}

pub fn write_marker(path: &Path, pause: &Pause) -> Result<(), String> {
    let text = serde_json::to_string(pause).map_err(|err| err.to_string())?;
    write_atomic(path, &format!("{text}\n"))
}

pub fn remove_marker(path: &Path) -> Result<(), String> {
    match fs::remove_file(path) {
        Err(err) if err.kind() != ErrorKind::NotFound => Err(format!("{}: {err}", path.display())),
        _ => Ok(()),
    }
}

fn write_atomic(path: &Path, text: &str) -> Result<(), String> {
    let dir = path
        .parent()
        .ok_or_else(|| format!("{}: no directory", path.display()))?;
    let name = path
        .file_name()
        .map_or_else(String::new, |n| n.to_string_lossy().into_owned());
    let tmp = dir.join(format!(".{name}.{}.tmp", std::process::id()));
    let written = write_new(&tmp, text)
        .and_then(|()| fs::rename(&tmp, path).map_err(|err| format!("{}: {err}", path.display())));
    if written.is_err() {
        let _ = fs::remove_file(&tmp);
    }
    written?;
    File::open(dir)
        .and_then(|dir| dir.sync_all())
        .map_err(|err| format!("{}: {err}", dir.display()))
}

fn write_new(tmp: &Path, text: &str) -> Result<(), String> {
    let fail = |err: std::io::Error| format!("{}: {err}", tmp.display());
    let _ = fs::remove_file(tmp);
    let mut file = OpenOptions::new()
        .create_new(true)
        .write(true)
        .mode(0o644)
        .open(tmp)
        .map_err(fail)?;
    file.write_all(text.as_bytes()).map_err(fail)?;
    file.sync_all().map_err(fail)
}
