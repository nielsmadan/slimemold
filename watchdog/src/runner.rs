use std::io::{Read, Write};
use std::os::fd::AsFd;
use std::os::unix::process::CommandExt;
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{self, Receiver};
use std::thread;
use std::time::{Duration, Instant};

use rustix::event::{PollFd, PollFlags, Timespec, poll};
use rustix::process::{Pid, Signal, kill_process_group, test_kill_process_group};

const PATH: &str = "/usr/bin:/bin:/usr/sbin:/sbin";
const GRACE: Duration = Duration::from_secs(2);
const SETTLE: Duration = Duration::from_millis(500);
const OUTPUT_LIMIT: usize = 1 << 20;

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct Output {
    pub(crate) code: Option<i32>,
    pub(crate) stdout: String,
    pub(crate) stderr: String,
}

pub(crate) fn run(
    argv: &[String],
    stdin: Option<&str>,
    timeout: Duration,
) -> Result<Output, String> {
    let (program, rest) = argv.split_first().ok_or("empty argv")?;
    let deadline = Instant::now() + timeout;
    let mut child = Command::new(program)
        .args(rest)
        .env_clear()
        .env("PATH", PATH)
        .stdin(if stdin.is_some() {
            Stdio::piped()
        } else {
            Stdio::null()
        })
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .process_group(0)
        .spawn()
        .map_err(|err| format!("{program}: {err}"))?;
    if let (Some(text), Some(mut pipe)) = (stdin, child.stdin.take()) {
        let text = text.to_string();
        thread::spawn(move || pipe.write_all(text.as_bytes()));
    }
    let stdout = drain(child.stdout.take(), deadline);
    let stderr = drain(child.stderr.take(), deadline);
    let code = wait(&mut child, deadline).map_err(|err| format!("{program}: {err}"))?;
    let collect = |pipe: &Receiver<String>| {
        pipe.recv_timeout(
            deadline
                .saturating_duration_since(Instant::now())
                .max(SETTLE),
        )
    };
    if let (Ok(stdout), Ok(stderr)) = (collect(&stdout), collect(&stderr)) {
        Ok(Output {
            code,
            stdout,
            stderr,
        })
    } else {
        stop_group(&mut child);
        // A process running as another user (under sudo) outlives this; its pipe is dropped with the reader.
        Err(format!(
            "{program}: exited, but a process it started kept its output open past {}s",
            timeout.as_secs()
        ))
    }
}

fn drain(pipe: Option<impl Read + AsFd + Send + 'static>, deadline: Instant) -> Receiver<String> {
    let (send, receive) = mpsc::channel();
    thread::spawn(move || {
        let bytes = pipe.map_or_else(|| Some(Vec::new()), |pipe| read_until(pipe, deadline));
        if let Some(bytes) = bytes {
            let text = String::from_utf8(bytes)
                .unwrap_or_else(|err| String::from_utf8_lossy(err.as_bytes()).into_owned());
            let _ = send.send(text);
        }
    });
    receive
}

fn read_until(mut pipe: impl Read + AsFd, deadline: Instant) -> Option<Vec<u8>> {
    let mut bytes = Vec::new();
    let mut chunk = [0_u8; 8192];
    loop {
        let remaining = deadline.saturating_duration_since(Instant::now()) + SETTLE;
        let timeout = Timespec::try_from(remaining).ok()?;
        let mut fds = [PollFd::new(&pipe, PollFlags::IN)];
        match poll(&mut fds, Some(&timeout)) {
            Ok(0) => return None,
            Ok(_) => {}
            Err(rustix::io::Errno::INTR) => continue,
            Err(_) => return Some(bytes),
        }
        match pipe.read(&mut chunk) {
            Ok(0) | Err(_) => return Some(bytes),
            Ok(n) => {
                let room = OUTPUT_LIMIT.saturating_sub(bytes.len());
                bytes.extend_from_slice(&chunk[..n.min(room)]);
            }
        }
    }
}

fn wait(child: &mut Child, deadline: Instant) -> Result<Option<i32>, String> {
    loop {
        match child.try_wait() {
            Ok(Some(status)) => return Ok(status.code()),
            Ok(None) if Instant::now() >= deadline => {
                stop_group(child);
                return Err("timed out".into());
            }
            Ok(None) => thread::sleep(Duration::from_millis(20)),
            Err(err) => return Err(err.to_string()),
        }
    }
}

// SIGTERM first: sudo relays it to the command it runs as another user, which SIGKILL would orphan.
fn stop_group(child: &mut Child) {
    let group = i32::try_from(child.id()).ok().and_then(Pid::from_raw);
    if let Some(group) = group {
        let _ = kill_process_group(group, Signal::TERM);
        let grace = Instant::now() + GRACE;
        while Instant::now() < grace && test_kill_process_group(group).is_ok() {
            let _ = child.try_wait();
            thread::sleep(Duration::from_millis(20));
        }
        let _ = kill_process_group(group, Signal::KILL);
    }
    let _ = child.kill();
    let _ = child.wait();
}

#[cfg(test)]
mod tests {
    use super::*;

    fn argv(args: &[&str]) -> Vec<String> {
        args.iter().map(std::string::ToString::to_string).collect()
    }

    #[test]
    fn captures_output_and_exit_code() {
        let out = run(
            &argv(&["/bin/sh", "-c", "echo out; echo err >&2; exit 3"]),
            None,
            Duration::from_secs(5),
        )
        .unwrap();
        assert_eq!(
            out,
            Output {
                code: Some(3),
                stdout: "out\n".into(),
                stderr: "err\n".into()
            }
        );
    }

    #[test]
    fn passes_stdin() {
        let out = run(
            &argv(&["/bin/cat"]),
            Some("{\"a\":1}"),
            Duration::from_secs(5),
        )
        .unwrap();
        assert_eq!(out.stdout, "{\"a\":1}");
    }

    #[test]
    fn arguments_are_not_a_shell_string() {
        let out = run(
            &argv(&["/bin/echo", "$HOME; rm -rf /"]),
            None,
            Duration::from_secs(5),
        )
        .unwrap();
        assert_eq!(out.stdout, "$HOME; rm -rf /\n");
    }

    #[test]
    fn kills_a_command_that_overruns() {
        let started = Instant::now();
        let err = run(
            &argv(&["/bin/sleep", "10"]),
            None,
            Duration::from_millis(200),
        )
        .unwrap_err();
        assert!(err.contains("timed out"), "{err}");
        assert!(started.elapsed() < Duration::from_secs(5));
    }

    #[test]
    fn reports_a_program_that_cannot_start() {
        let err = run(
            &argv(&["/nonexistent/program"]),
            None,
            Duration::from_secs(5),
        )
        .unwrap_err();
        assert!(err.starts_with("/nonexistent/program:"), "{err}");
    }

    fn gone(pid: &str) -> bool {
        let deadline = Instant::now() + Duration::from_secs(5);
        while Instant::now() < deadline {
            let alive = Command::new("/bin/kill")
                .args(["-0", pid])
                .stderr(Stdio::null())
                .status()
                .unwrap();
            if alive.code() == Some(1) {
                return true;
            }
            thread::sleep(Duration::from_millis(50));
        }
        false
    }

    #[test]
    fn a_timeout_also_stops_the_commands_children() {
        let dir = tempfile::tempdir().unwrap();
        let pidfile = dir.path().join("grandchild");
        let script = format!("/bin/sleep 30 & echo $! > '{}'; wait", pidfile.display());
        let err = run(
            &argv(&["/bin/sh", "-c", &script]),
            None,
            Duration::from_secs(1),
        )
        .unwrap_err();
        assert!(err.contains("timed out"), "{err}");
        let pid = std::fs::read_to_string(&pidfile).unwrap();
        assert!(gone(pid.trim()), "grandchild {} still running", pid.trim());
    }

    #[test]
    fn a_background_process_holding_the_output_is_cut_off() {
        let dir = tempfile::tempdir().unwrap();
        let pidfile = dir.path().join("lingering");
        let script = format!(
            "/bin/sleep 30 & echo $! > '{}'; echo slimemold 1.0.0",
            pidfile.display()
        );
        let started = Instant::now();
        let err = run(
            &argv(&["/bin/sh", "-c", &script]),
            None,
            Duration::from_secs(1),
        )
        .unwrap_err();
        assert!(err.contains("kept its output open"), "{err}");
        assert!(started.elapsed() < Duration::from_secs(10));
        let pid = std::fs::read_to_string(&pidfile).unwrap();
        assert!(gone(pid.trim()), "lingering {} still running", pid.trim());
    }

    #[test]
    fn output_beyond_the_limit_is_dropped() {
        let out = run(
            &argv(&["/bin/sh", "-c", "/usr/bin/yes | /usr/bin/head -c 3000000"]),
            None,
            Duration::from_secs(20),
        )
        .unwrap();
        assert_eq!((out.code, out.stdout.len()), (Some(0), 1 << 20));
    }
}
