use std::collections::VecDeque;
use std::ffi::OsString;
use std::fmt::Write as _;
use std::fs::{self, File, Metadata, OpenOptions, TryLockError};
use std::io::{ErrorKind, Read};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Component, Path, PathBuf};
use std::thread;
use std::time::{Duration, Instant};

use rustix::fs::OFlags;
use serde::Serialize;
use serde_json::{Map, Value};

use crate::store::{self, MarkerRemoval};
use crate::timefmt::utc;
use crate::{config, runner};

pub const MARKER_LIMIT: usize = 4096;
pub const REASON_LIMIT: usize = 500;
const POLICY_LIMIT: usize = 65_536;
// Set whatever the umask, since the clock reads the marker as another user.
const MARKER_MODE: u32 = 0o644;
const MAX_LINKS: usize = 40;
const LOCK_POLL: Duration = Duration::from_millis(50);
const SYSCTL_TIMEOUT: Duration = Duration::from_secs(10);

pub struct Site<'a> {
    pub policy: &'a Path,
    pub owner: u32,
    pub lock_wait: Duration,
}

struct Place {
    policy: PathBuf,
    policy_mode: u32,
    marker: PathBuf,
    // Every directory passed on the way to either file, with its mode.
    passed: Vec<(PathBuf, u32)>,
}

pub struct Stop {
    pub by: String,
    pub at: i64,
    pub id: String,
    pub reason: Option<String>,
    pub until_boot: bool,
}

#[derive(Debug, PartialEq, Eq)]
pub struct Done {
    pub text: String,
    pub complete: bool,
}

#[derive(Serialize)]
struct Record<'a> {
    by: &'a str,
    at: i64,
    reason: Option<&'a str>,
    request: &'static str,
    id: &'a str,
    #[serde(skip_serializing_if = "Option::is_none")]
    until: Option<&'static str>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct Seen {
    dev: u64,
    ino: u64,
    changed: (i64, i64),
}

impl Seen {
    fn of(meta: &Metadata) -> Self {
        Self {
            dev: meta.dev(),
            ino: meta.ino(),
            changed: (meta.ctime(), meta.ctime_nsec()),
        }
    }

    fn at(marker: &Path) -> Result<Option<Self>, String> {
        match fs::symlink_metadata(marker) {
            Ok(meta) => Ok(Some(Self::of(&meta))),
            Err(err) if err.kind() == ErrorKind::NotFound => Ok(None),
            Err(err) => Err(format!("{}: {err}", marker.display())),
        }
    }
}

pub fn stop(site: &Site, stop: &Stop) -> Result<Done, String> {
    let marker = place(site)?.marker;
    let text = render(stop)?;
    let _lock = lock(&marker, site.lock_wait)?;
    let earlier = Seen::at(&marker)?.is_some();
    let unconfirmed = in_place(
        &marker,
        &text,
        store::write_atomic_as(&marker, &text, Some(MARKER_MODE)),
    )
    .map_err(|err| {
        let held = if earlier {
            "; the earlier marker still pauses starts"
        } else {
            ""
        };
        format!("cannot write the pause marker: {err}{held}")
    })?;
    let mut lines = vec![format!(
        "starts are paused and a shutdown is requested ({})",
        stop.id
    )];
    lines.extend(earlier.then(|| "this replaces an earlier pause".into()));
    lines.push(if stop.until_boot {
        "`slimemold-fleet boot` lifts the pause at the next boot; `slimemold-fleet start` lifts it earlier".into()
    } else {
        "`slimemold-fleet start` lifts the pause".into()
    });
    lines.push("progress, as the fleet's user: `slimemold cycle status`".into());
    lines.extend(unconfirmed.as_ref().map(|err| {
        format!("FAILED to confirm that the marker is on disk: {err}; it may be lost in a crash")
    }));
    Ok(Done {
        text: lines.join("\n"),
        complete: unconfirmed.is_none(),
    })
}

pub fn start(site: &Site) -> Result<Done, String> {
    let marker = place(site)?.marker;
    let Some(seen) = Seen::at(&marker)? else {
        return Ok(not_paused());
    };
    let _lock = lock(&marker, site.lock_wait)?;
    remove(
        &marker,
        seen,
        "the pause is lifted; the clock starts the recorded sessions at its next runs",
    )
}

pub fn boot(site: &Site, booted_at: impl FnOnce() -> Result<i64, String>) -> Result<Done, String> {
    let marker = place(site)?.marker;
    if Seen::at(&marker)?.is_none() {
        return Ok(not_paused());
    }
    let _lock = lock(&marker, site.lock_wait)?;
    let kept = |why: String| Done {
        text: format!("the pause stays: {why}"),
        complete: true,
    };
    let (seen, record) = match read_record(&marker, site.owner) {
        Ok(found) => found,
        Err(why) => return Ok(kept(why)),
    };
    if let Err(why) = ends_at_boot(&record) {
        return Ok(kept(why));
    }
    let at = match set_at(&record) {
        Ok(at) => at,
        Err(why) => return Ok(kept(why)),
    };
    if at.max(seen.changed.0) >= booted_at()? {
        return Ok(kept("it does not clearly predate this boot".into()));
    }
    let lifted = format!("lifted the pause of {}, set until boot", utc(at));
    remove(&marker, seen, &lifted)
}

// The clock runs as another user, so a file or directory that shuts out both its group and
// others is out of its reach. Tests pass their own root; the installed command passes "/".
pub fn check(site: &Site, root: &Path) -> Result<Done, String> {
    let Place {
        policy,
        policy_mode,
        marker,
        passed,
    } = place(site)?;
    let open_to = |mode: u32, needed: u32| {
        [needed << 3, needed]
            .iter()
            .any(|bits| mode & bits == *bits)
    };
    let closed = passed
        .iter()
        .find(|(dir, mode)| {
            let needed = if marker.parent() == Some(dir) {
                0o5
            } else {
                0o1
            };
            dir.starts_with(root) && !open_to(*mode, needed)
        })
        .map(|(dir, _)| dir)
        .or_else(|| (!open_to(policy_mode, 0o4)).then_some(&policy));
    if let Some(path) = closed {
        return Err(format!(
            "{}: its mode lets only its owner in, so the clock cannot use it",
            path.display()
        ));
    }
    let state = if Seen::at(&marker)?.is_some() {
        "paused"
    } else {
        "not paused"
    };
    Ok(Done {
        text: format!("ready: the marker is {}; {state}", marker.display()),
        complete: true,
    })
}

pub fn system_boot() -> Result<i64, String> {
    let argv = ["/usr/sbin/sysctl", "-n", "kern.boottime"].map(String::from);
    let out = runner::run(&argv, None, SYSCTL_TIMEOUT)
        .map_err(|err| format!("cannot read the boot time: {err}"))?;
    (out.code == Some(0))
        .then(|| boot_time(&out.stdout))
        .flatten()
        .ok_or_else(|| "cannot read the boot time: sysctl gave no usable answer".into())
}

pub fn fresh_id() -> Result<String, String> {
    let mut bytes = [0_u8; 16];
    File::open("/dev/urandom")
        .and_then(|mut source| source.read_exact(&mut bytes))
        .map_err(|err| format!("/dev/urandom: {err}"))?;
    Ok(bytes.iter().fold(String::new(), |mut id, byte| {
        let _ = write!(id, "{byte:02x}");
        id
    }))
}

fn in_place(
    marker: &Path,
    text: &str,
    written: Result<(), String>,
) -> Result<Option<String>, String> {
    match written {
        Ok(()) => Ok(None),
        Err(err)
            if read_regular(marker, MARKER_LIMIT)
                .is_ok_and(|(_, found)| found == text.as_bytes()) =>
        {
            Ok(Some(err))
        }
        Err(err) => Err(err),
    }
}

fn not_paused() -> Done {
    Done {
        text: "not paused".into(),
        complete: true,
    }
}

fn render(stop: &Stop) -> Result<String, String> {
    if stop
        .reason
        .as_ref()
        .is_some_and(|reason| reason.chars().count() > REASON_LIMIT)
    {
        return Err(format!(
            "the reason is longer than {REASON_LIMIT} characters"
        ));
    }
    let record = Record {
        by: &stop.by,
        at: stop.at,
        reason: stop.reason.as_deref(),
        request: "shutdown",
        id: &stop.id,
        until: stop.until_boot.then_some("boot"),
    };
    let text = serde_json::to_string(&record).map_err(|err| err.to_string())? + "\n";
    if text.len() > MARKER_LIMIT {
        return Err(format!(
            "the marker would take {} bytes, and the clock reads at most {MARKER_LIMIT}",
            text.len()
        ));
    }
    Ok(text)
}

fn place(site: &Site) -> Result<Place, String> {
    let mut passed = Vec::new();
    let policy = in_protected_directory(site.policy, site.owner, &mut passed)?;
    let named = |err: String| format!("{}: {err}", policy.display());
    let (meta, raw) = read_regular(&policy, POLICY_LIMIT).map_err(named)?;
    trusted(&policy, &meta, site.owner)?;
    let text = String::from_utf8(raw).map_err(|err| named(err.to_string()))?;
    let marker = config::pause_marker_from(&text).map_err(named)?;
    Ok(Place {
        marker: in_protected_directory(&marker, site.owner, &mut passed)?,
        policy_mode: meta.mode(),
        policy,
        passed,
    })
}

fn read_regular(path: &Path, limit: usize) -> Result<(Metadata, Vec<u8>), String> {
    let file = OpenOptions::new()
        .read(true)
        .custom_flags((OFlags::NOFOLLOW | OFlags::NONBLOCK).bits().cast_signed())
        .open(path)
        .map_err(|err| err.to_string())?;
    let meta = file.metadata().map_err(|err| err.to_string())?;
    if !meta.is_file() {
        return Err("not a regular file".into());
    }
    let mut raw = Vec::new();
    file.take(limit as u64 + 1)
        .read_to_end(&mut raw)
        .map_err(|err| err.to_string())?;
    if raw.len() > limit {
        return Err(format!("longer than {limit} bytes"));
    }
    Ok((meta, raw))
}

fn trusted(path: &Path, meta: &Metadata, owner: u32) -> Result<(), String> {
    if meta.uid() != 0 && meta.uid() != owner {
        return Err(format!("{}: must be owned by root", path.display()));
    }
    if meta.mode() & 0o022 != 0 {
        return Err(format!(
            "{}: must not be writable by group or others",
            path.display()
        ));
    }
    Ok(())
}

fn in_protected_directory(
    path: &Path,
    owner: u32,
    passed: &mut Vec<(PathBuf, u32)>,
) -> Result<PathBuf, String> {
    let (Some(dir), Some(name)) = (path.parent(), path.file_name()) else {
        return Err(format!("{}: not a file path", path.display()));
    };
    Ok(protected_directory(dir, owner, passed)?.join(name))
}

fn protected_directory(
    dir: &Path,
    owner: u32,
    passed: &mut Vec<(PathBuf, u32)>,
) -> Result<PathBuf, String> {
    let look = |path: &Path| {
        fs::symlink_metadata(path).map_err(|err| format!("{}: {err}", path.display()))
    };
    let mut current = PathBuf::from("/");
    let mut enter = |path: &Path, meta: &Metadata| {
        passed.push((path.to_path_buf(), meta.mode()));
        trusted(path, meta, owner)
    };
    enter(&current, &look(&current)?)?;
    let mut pending = names(dir);
    let mut links = 0;
    while let Some(name) = pending.pop_front() {
        if name == ".." {
            current.pop();
            continue;
        }
        let next = current.join(&name);
        let meta = look(&next)?;
        if meta.is_symlink() {
            links += 1;
            if links > MAX_LINKS {
                return Err(format!("{}: too many symlinks", dir.display()));
            }
            let target =
                fs::read_link(&next).map_err(|err| format!("{}: {err}", next.display()))?;
            if target.is_absolute() {
                current = PathBuf::from("/");
            }
            let mut ahead = names(&target);
            ahead.append(&mut pending);
            pending = ahead;
            continue;
        }
        if !meta.is_dir() {
            return Err(format!("{}: not a directory", next.display()));
        }
        enter(&next, &meta)?;
        current = next;
    }
    Ok(current)
}

fn names(path: &Path) -> VecDeque<OsString> {
    path.components()
        .filter(|part| matches!(part, Component::Normal(_) | Component::ParentDir))
        .map(|part| part.as_os_str().to_os_string())
        .collect()
}

fn lock(marker: &Path, wait: Duration) -> Result<File, String> {
    let name = marker.file_name().map_or_else(String::new, |name| {
        format!(".{}.lock", name.to_string_lossy())
    });
    let path = marker.with_file_name(name);
    let fail = |err: std::io::Error| format!("{}: {err}", path.display());
    let lock = OpenOptions::new()
        .create(true)
        .truncate(false)
        .write(true)
        .mode(0o600)
        .custom_flags((OFlags::NOFOLLOW | OFlags::NONBLOCK).bits().cast_signed())
        .open(&path)
        .map_err(fail)?;
    let deadline = Instant::now() + wait;
    loop {
        match lock.try_lock() {
            Ok(()) => return Ok(lock),
            Err(TryLockError::WouldBlock) if Instant::now() < deadline => thread::sleep(LOCK_POLL),
            Err(TryLockError::WouldBlock) => {
                return Err("another slimemold-fleet command is still running; try again".into());
            }
            Err(TryLockError::Error(err)) => return Err(fail(err)),
        }
    }
}

fn remove(marker: &Path, seen: Seen, done: &str) -> Result<Done, String> {
    match Seen::at(marker)? {
        None => return Ok(not_paused()),
        Some(now) if now != seen => {
            return Err("a newer pause was set in the meantime; it stays".into());
        }
        Some(_) => {}
    }
    Ok(match store::remove_marker(marker)? {
        MarkerRemoval::Absent => not_paused(),
        MarkerRemoval::Removed => Done {
            text: done.into(),
            complete: true,
        },
        MarkerRemoval::RemovedButUnverified(err) => Done {
            text: format!("removed the pause marker, but could not verify its directory: {err}"),
            complete: false,
        },
    })
}

fn read_record(marker: &Path, owner: u32) -> Result<(Seen, Map<String, Value>), String> {
    let (meta, raw) = read_regular(marker, MARKER_LIMIT)
        .map_err(|err| format!("the marker cannot be read: {err}"))?;
    trusted(marker, &meta, owner)?;
    match serde_json::from_slice(&raw) {
        Ok(Value::Object(record)) => Ok((Seen::of(&meta), record)),
        _ => Err("the marker is not one JSON object".into()),
    }
}

fn ends_at_boot(record: &Map<String, Value>) -> Result<(), String> {
    match record.get("until") {
        None | Some(Value::Null) => Err("it was not set until boot".into()),
        Some(Value::String(until)) if until == "boot" => Ok(()),
        Some(_) => Err("its `until` is not one this version knows".into()),
    }
}

fn set_at(record: &Map<String, Value>) -> Result<i64, String> {
    record
        .get("at")
        .and_then(Value::as_i64)
        .filter(|at| *at >= 0)
        .ok_or_else(|| "its `at` is not a time in whole seconds".into())
}

fn boot_time(text: &str) -> Option<i64> {
    text.strip_prefix("{ sec = ")?
        .split_once(',')?
        .0
        .parse()
        .ok()
        .filter(|at| *at > 0)
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    #[test]
    fn a_time_must_be_whole_seconds() {
        for at in [
            json!(null),
            json!("soon"),
            json!(true),
            json!(1.5),
            json!(-1),
        ] {
            let record = json!({ "at": at });
            assert_eq!(
                set_at(record.as_object().unwrap()),
                Err("its `at` is not a time in whole seconds".into())
            );
        }
        assert!(set_at(&Map::new()).is_err());
        assert_eq!(set_at(json!({"at": 7}).as_object().unwrap()), Ok(7));
    }

    #[test]
    fn reads_what_sysctl_prints() {
        assert_eq!(
            boot_time("{ sec = 1797505377, usec = 484741 } Thu Dec 17 12:02:57 2026\n"),
            Some(1_797_505_377)
        );
        for text in [
            "",
            "1797505377",
            "{ sec = soon, usec = 0 }",
            "{ sec = 0, usec = 0 }",
        ] {
            assert_eq!(boot_time(text), None, "{text}");
        }
    }

    #[test]
    fn only_the_marker_that_was_seen_is_removed() {
        let temp = tempfile::tempdir().unwrap();
        let marker = temp.path().join("paused");
        fs::write(&marker, "first").unwrap();
        let first = Seen::at(&marker).unwrap().unwrap();
        store::write_atomic_as(&marker, "second", None).unwrap();
        assert_eq!(
            remove(&marker, first, "lifted"),
            Err("a newer pause was set in the meantime; it stays".into())
        );
        assert_eq!(fs::read_to_string(&marker).unwrap(), "second");

        let second = Seen::at(&marker).unwrap().unwrap();
        assert_eq!(remove(&marker, second, "lifted").unwrap().text, "lifted");
        assert_eq!(remove(&marker, second, "lifted").unwrap(), not_paused());
    }

    #[test]
    fn a_failed_write_is_told_apart_from_one_that_took_effect() {
        let temp = tempfile::tempdir().unwrap();
        let marker = temp.path().join("paused");
        let failed = || Err("no sync".to_string());
        fs::write(&marker, "earlier").unwrap();
        assert_eq!(in_place(&marker, "new", failed()), Err("no sync".into()));
        fs::write(&marker, "new").unwrap();
        assert_eq!(
            in_place(&marker, "new", failed()),
            Ok(Some("no sync".into()))
        );
    }
}
