use std::ffi::OsStr;
use std::fs::{self, File, OpenOptions};
use std::io::{ErrorKind, Read, Write};
use std::os::fd::OwnedFd;
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};

use rustix::fs::{AtFlags, Mode, OFlags, Stat, fstat, open, openat, stat, statat, unlinkat};
use rustix::io::Errno;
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

struct MarkerDirectory<'a> {
    path: &'a Path,
    fd: OwnedFd,
}

impl<'a> MarkerDirectory<'a> {
    fn open(marker: &'a Path) -> Result<(Self, &'a OsStr), String> {
        let (Some(path), Some(name)) = (marker.parent(), marker.file_name()) else {
            return Err(format!("invalid pause marker path {}", marker.display()));
        };
        let fd = open(
            path,
            OFlags::RDONLY | OFlags::DIRECTORY | OFlags::CLOEXEC,
            Mode::empty(),
        )
        .map_err(|err| {
            format!(
                "cannot verify pause marker directory {}: {err}",
                path.display()
            )
        })?;
        Ok((Self { path, fd }, name))
    }

    fn marker_metadata(&self, name: &OsStr) -> Result<Option<Stat>, String> {
        let entry = statat(&self.fd, name, AtFlags::SYMLINK_NOFOLLOW);
        self.verify()?;
        match entry {
            Ok(meta) => Ok(Some(meta)),
            Err(Errno::NOENT) => Ok(None),
            Err(err) => Err(format!(
                "cannot check pause marker {}: {err}",
                self.path.join(name).display()
            )),
        }
    }

    fn verify(&self) -> Result<(), String> {
        let fail = |err: Errno| {
            format!(
                "cannot verify pause marker directory {}: {err}",
                self.path.display()
            )
        };
        let opened = fstat(&self.fd).map_err(fail)?;
        let current = stat(self.path).map_err(fail)?;
        if (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino) {
            return Err(format!(
                "pause marker directory {} changed during the check",
                self.path.display()
            ));
        }
        Ok(())
    }
}

pub fn read_marker(path: &Path, now: i64) -> Result<Option<Pause>, String> {
    let (dir, name) = MarkerDirectory::open(path)?;
    let Some(meta) = dir.marker_metadata(name)? else {
        return Ok(None);
    };
    let unreadable = || Pause {
        by: "unknown".into(),
        at: if meta.st_mtime < 0 {
            now
        } else {
            meta.st_mtime
        },
        reason: Some("the pause marker could not be read".into()),
    };
    let mut text = String::new();
    let pause = openat(
        &dir.fd,
        name,
        OFlags::RDONLY | OFlags::NONBLOCK | OFlags::CLOEXEC,
        Mode::empty(),
    )
    .ok()
    .and_then(|fd| File::from(fd).read_to_string(&mut text).ok())
    .and_then(|_| serde_json::from_str(&text).ok())
    .unwrap_or_else(unreadable);
    dir.verify()?;
    Ok(Some(pause))
}

pub fn write_marker(path: &Path, pause: &Pause) -> Result<(), String> {
    let text = serde_json::to_string(pause).map_err(|err| err.to_string())?;
    write_atomic(path, &format!("{text}\n"))
}

pub(crate) enum MarkerRemoval {
    Absent,
    Removed,
    RemovedButUnverified(String),
}

pub(crate) fn remove_marker(path: &Path) -> Result<MarkerRemoval, String> {
    let (dir, name) = MarkerDirectory::open(path)?;
    if dir.marker_metadata(name)?.is_none() {
        return Ok(MarkerRemoval::Absent);
    }
    match unlinkat(&dir.fd, name, AtFlags::empty()) {
        Ok(()) => Ok(match dir.verify() {
            Ok(()) => MarkerRemoval::Removed,
            Err(err) => MarkerRemoval::RemovedButUnverified(err),
        }),
        Err(Errno::NOENT) => {
            dir.verify()?;
            Ok(MarkerRemoval::Removed)
        }
        Err(err) => Err(format!("{}: {err}", path.display())),
    }
}

fn write_atomic(path: &Path, text: &str) -> Result<(), String> {
    write_atomic_as(path, text, None)
}

pub(crate) fn write_atomic_as(
    path: &Path,
    text: &str,
    exact_mode: Option<u32>,
) -> Result<(), String> {
    let dir = path
        .parent()
        .ok_or_else(|| format!("{}: no directory", path.display()))?;
    let name = path
        .file_name()
        .map_or_else(String::new, |n| n.to_string_lossy().into_owned());
    let tmp = dir.join(format!(".{name}.{}.tmp", std::process::id()));
    let written = write_new(&tmp, text, exact_mode)
        .and_then(|()| fs::rename(&tmp, path).map_err(|err| format!("{}: {err}", path.display())));
    if written.is_err() {
        let _ = fs::remove_file(&tmp);
    }
    written?;
    File::open(dir)
        .and_then(|dir| dir.sync_all())
        .map_err(|err| format!("{}: {err}", dir.display()))
}

fn write_new(tmp: &Path, text: &str, exact_mode: Option<u32>) -> Result<(), String> {
    let fail = |err: std::io::Error| format!("{}: {err}", tmp.display());
    let _ = fs::remove_file(tmp);
    let mut file = OpenOptions::new()
        .create_new(true)
        .write(true)
        .mode(0o644)
        .open(tmp)
        .map_err(fail)?;
    if let Some(mode) = exact_mode {
        file.set_permissions(fs::Permissions::from_mode(mode))
            .map_err(fail)?;
    }
    file.write_all(text.as_bytes()).map_err(fail)?;
    file.sync_all().map_err(fail)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_open_directory_cannot_confirm_absence_after_it_is_replaced() {
        let temp = tempfile::tempdir().unwrap();
        let path = temp.path().join("marker");
        fs::create_dir(&path).unwrap();
        let marker = path.join("paused");
        let (dir, name) = MarkerDirectory::open(&marker).unwrap();
        fs::rename(&path, temp.path().join("old")).unwrap();
        fs::create_dir(&path).unwrap();

        let error = dir.marker_metadata(name).unwrap_err();
        assert_eq!(
            error,
            format!(
                "pause marker directory {} changed during the check",
                path.display()
            )
        );
    }
}
