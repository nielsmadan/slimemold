# Health contract

The deploy watchdog (`watchdog/`) judges each Slime Mold deploy only through the commands and files below. It never imports or links Slime Mold's code, so this document is the whole interface between them. A change to anything here is a change to the contract: a compatible addition keeps the schema version, and anything else raises it.

## Commands

The watchdog runs each command as an argv list from its own config, with a timeout. A command that cannot start, times out, exits with a code not listed here, or leaves a process holding its output open after it exits produces no result. Standard output beyond 1 MiB is dropped.

| Command | Exit codes | Standard output | No result means |
|---|---|---|---|
| `slimemold --version` | 0 | One line: `slimemold X.Y.Z` or `slimemold X.Y.Z+COMMIT` | The watchdog cannot judge, and alerts |
| `slimemold health --json` | 0 every job healthy, 1 at least one job unhealthy | One health document | The watchdog cannot judge, and alerts |
| `slimemold selfcheck --json` | 0 every check passed, 1 at least one check failed | One self-check document | The self-check failed |

`X.Y.Z` is exactly three non-negative decimal integers separated by dots, with no leading zeros, prefix or suffix: `0.2.0` and `1.10.3`, never `v0.2.0`, `0.2.0rc1` or `01.2.0`. A release prints `X.Y.Z` alone. A build made from a commit on main prints `X.Y.Z+COMMIT`, where `COMMIT` is the first 12 characters of that commit's ID in lowercase hexadecimal: `0.2.0+af23184a7120`. The whole string is the version, so two builds of one release from different commits are different versions. Every `version` field below holds the same string `--version` prints.

Exit code 1 is still a result: the document on standard output says what is wrong. For health the exit code is only a summary, and the watchdog judges the document. Standard error is for people and is only logged.

## Rules for both documents

- Each document is one JSON object with a top-level integer `schema_version`, the major version of its shape. This document describes version 1 of both.
- A `schema_version` the reader does not know means the reader cannot judge. The watchdog alerts and takes no other action; it never rolls back because of a version it does not know.
- Unknown fields are ignored. Adding a field is a compatible change and keeps the schema version; removing or retyping a field, or changing what one means, raises it.
- Times are integer Unix seconds, UTC.
- An optional field is either absent or `null`; both mean the same.

## Health document

`slimemold health --json` reports every scheduled job from the job-run records in Slime Mold's state directory.

```json
{
  "schema_version": 1,
  "version": "0.2.0",
  "generated_at": 1800000900,
  "jobs": [
    {
      "name": "clock-tick",
      "expected_interval_secs": 300,
      "last_run_at": 1800000600,
      "last_success_at": 1800000600,
      "last_error": null,
      "launchd_last_exit": 0,
      "failed_runs": [],
      "missed_slots": [],
      "healthy": true,
      "reason": null
    }
  ]
}
```

| Field | Type | Meaning |
|---|---|---|
| `version` | string | The Slime Mold version that produced the document, as `--version` prints it |
| `commit` | string or null, optional | The full ID of the commit the build was made from; null when the build does not know it |
| `generated_at` | integer | When the document was produced |
| `jobs` | array | One entry per scheduled job; never empty |
| `jobs[].name` | string | The job's name, unique in the document |
| `jobs[].expected_interval_secs` | integer, optional | How often the job is meant to run |
| `jobs[].last_run_at` | integer, optional | When the job last started |
| `jobs[].last_success_at` | integer, optional | When the job last finished without error |
| `jobs[].last_error` | object, optional | The latest failure Slime Mold recorded: `at` (integer) and `message` (string) |
| `jobs[].launchd_last_exit` | integer, optional | The last exit status launchd reports for the job's LaunchAgent; 0 is success. It belongs to the run that started at `last_run_at` |
| `jobs[].failed_runs` | array, optional | Every run in the 24 hours before `generated_at` that ended with a non-zero exit status, from Slime Mold's own job-run records: `started_at` (integer) and `exit` (integer). It catches a failure that a later successful run hides from `launchd_last_exit` |
| `jobs[].missed_slots` | array of integers | Due times, in the 24 hours before `generated_at`, of scheduler slots that never started: a slot is missed once the next slot came due without it having started. Slots that fell due while the pause marker existed are left out. Empty when none |
| `jobs[].healthy` | boolean | Slime Mold's own judgement of the job |
| `jobs[].reason` | string, optional | Why the job is unhealthy; set whenever `healthy` is false |

### Leftover sessions

The optional `leftover_sessions` object is an observation, separate from job health. It never changes any job field, the exit code, or the watchdog's rollback evidence.

```json
{
  "leftover_sessions": {
    "status": "ok",
    "issues": [],
    "findings": [
      {
        "id": "example.pi.8ae0a6be854545872ad102093c18de75",
        "agent": "example",
        "harness": "pi",
        "launch_id": "e9a1fbd1979c4172a8b0af39e21f5ea2",
        "session_id": "example-session",
        "reason": "duplicate",
        "processes": [{"pid": 2143, "started_at": 1800000630}]
      }
    ]
  }
}
```

| Field | Type | Meaning |
|---|---|---|
| `status` | string | `ok` for a usable inventory with no known gaps; `partial` when some evidence is missing, ambiguous or changing; `unavailable` when a required source could not be read safely |
| `issues` | array of strings | Diagnostic codes for evidence gaps. A reader must tolerate new codes |
| `findings` | array | At most one finding per positively identified launch. A partial inventory can still contain verified findings |
| `findings[].id` | string | Opaque deduplication key based on the launch's primary member record. A change of reason, bound session ID, or surviving processes does not change it |
| `findings[].agent`, `harness` | strings | The recorded fleet name and harness |
| `findings[].launch_id` | string | The recorded launch ID, scoped to `agent` and `harness`; Codex may reuse it |
| `findings[].session_id` | string or null | The native session ID recorded at launch, when known; not a current binding |
| `findings[].reason` | string | `duplicate`: another recorded launch has the verified live binding. `unbound`: there is no binding or the binding failed. `ended`: the native process's exit was recorded and verified, yet another process from that launch is still live |
| `findings[].processes` | array | The surviving processes verified by `pid` and `started_at` (integer Unix seconds) |

Ownership requires a managed launch record and a live PID with the same start time. It covers the host and harness child recorded at start, or the Pi process; it does not discover later descendants. Pane names, unrelated interactive processes and missing rows do not establish ownership. A Codex server and terminal with one launch ID are one launch when their evidence agrees. The server is the primary member; an observation based only on the terminal is partial and uses the terminal's key. The reader withholds verdicts for conflicting binding claims, reused IDs with ambiguous generations, changing snapshots, and starts or exits still settling. Missing end evidence is not proof of an end. An unmatched live binding can be a launch that predates the recorder; it gives a partial result, not a clean one. Earlier launches without any binding or record can be invisible to this check.

The observation joins the launch records and Bellhop bindings under the same XDG state root. It is omitted when `--state-dir` selects a different history directory. With a nonempty Bellhop WAL, health reads a bounded private scratch copy of the database and WAL and rechecks the sources. The reader does not checkpoint or repair the live store or modify its sidecars. It withholds findings when the sources change during sampling or cannot be read safely. Health neither changes records nor stops sessions, and findings contain no command arguments or environment values.

## Self-check document

`slimemold selfcheck --json` checks that the installed version can do its work. It runs in seconds and changes nothing.

```json
{
  "schema_version": 1,
  "version": "0.2.0",
  "generated_at": 1800000060,
  "checks": [
    {"name": "binary_starts", "pass": true, "message": "slimemold 0.2.0"},
    {"name": "config_parses", "pass": true, "message": "~/.config/slimemold/config.toml"},
    {"name": "store_opens", "pass": true, "message": "job-run store opened"},
    {"name": "jobs_loaded", "pass": true, "message": "launchd has loaded 1 of 1 jobs"}
  ]
}
```

| Field | Type | Meaning |
|---|---|---|
| `version` | string | The Slime Mold version that ran the checks |
| `commit` | string or null, optional | The full ID of the commit the build was made from; null when the build does not know it |
| `generated_at` | integer | When the checks ran |
| `checks` | array | Each named check, in order |
| `checks[].name` | string | One of the names below; a later version may add more |
| `checks[].pass` | boolean | Whether the check passed |
| `checks[].message` | string, optional | What was checked or what went wrong |

The checks in version 1:

| Name | Passes when |
|---|---|
| `binary_starts` | The command started; it is always present and passes in any document that is printed at all |
| `config_parses` | Slime Mold's config and the service policy in `/etc/slimemold/clock.toml` load without error |
| `store_opens` | The job-run store in the state directory opens for reading and writing |
| `jobs_loaded` | launchd has loaded every LaunchAgent that should be loaded |

## How the watchdog reads the results

- **The deploy.** A deploy starts when the watchdog first reads a version from `--version` that differs from the last one it saw. Its window starts then, which can be up to one poll interval after the install; a failure between the install and that first poll is not counted.
- **Self-check.** It runs at the first poll that sees the version, within `selfcheck_deadline_secs`. A self-check passes only when the document's `schema_version` is known, its `version` equals the one `--version` printed, every check passes and the command exited 0. A self-check that cannot start, times out, exits with a code other than 0 or 1, prints no valid document, reports no checks or reports a failed check is a failure. A schema version the watchdog does not know, or a `version` that differs from `--version`, means it cannot judge; it runs the self-check again at the next poll.
- **Health.** In the health window after a deploy, the watchdog counts two kinds of failure from the health documents it collects: a run that started after the deploy and ended non-zero, from `launchd_last_exit` or `failed_runs`, and a missed slot due after the deploy. A run counts once by its job and `started_at`, however many documents or sources report it, and each slot counts once. A health document from another version than the one being judged, one with no jobs, or one it cannot read means it cannot judge. A job reported unhealthy for any other reason raises an alert, not a rollback.
- **Builds from a commit.** A build from a commit is judged like a release, but the watchdog never rolls one back and never rolls back to one: when the failed version or the last good one is `X.Y.Z+COMMIT`, it alerts that the rollback is withheld, names the last good version and changes nothing. A printed version does not say which install directory it came from, so switching between such builds is done by hand. Builds of one release have no order among themselves; for a pin, a build counts as its release.
- **Pauses.** While the pause marker exists the watchdog runs neither command. Runs that started and slots that fell due while it existed do not count, and the window is extended by the time it existed.

## Pause marker

The watchdog's kill switch writes a pause marker file. While it exists, Slime Mold starts no autonomous work: `tick --as-clock` refuses to run and exits 0, which is not a run and not a failure. Interactive commands a person runs keep working.

- **Where.** Slime Mold and the watchdog both read the marker's path only from the `pause_marker` key of `/etc/slimemold/clock.toml`, which the administrator owns, so the two cannot disagree. No other config, environment variable or argument can set or override it.
- **Who writes it.** The watchdog's service user, in a directory the shared user cannot write. The file holds one JSON object with `by` (who paused), `at` (integer time) and `reason` (string or `null`); Slime Mold needs only to test that the path exists.
- **Failing closed.** With `pause_marker` set, Slime Mold treats autonomous work as paused, and reports why, when the marker's directory is missing, is not a directory, or is writable by the shared user, group or others, and when the path exists as anything at all, a symlink included. Without `pause_marker` the kill switch is not installed and nothing is paused.
- **Self-check.** `jobs_loaded` passes for a LaunchAgent the kill switch booted out while the marker exists.
- Clearing the marker is the watchdog's `resume`; nothing in Slime Mold removes it.
