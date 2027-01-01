# Health contract

The deploy watchdog (`watchdog/`) judges each Slime Mold deploy only through the commands and files below. It never imports or links Slime Mold's code, so this document is the whole interface between them. A change to anything here is a change to the contract: a compatible addition keeps the schema version, and anything else raises it.

## Commands

The watchdog runs each command as an argv list from its own config, with a timeout. A command that cannot start, times out, exits with a code not listed here, or leaves a process holding its output open after it exits produces no result. Standard output beyond 1 MiB is dropped.

| Command | Exit codes | Standard output | No result means |
|---|---|---|---|
| `slimemold --version` | 0 | One line: `slimemold X.Y.Z` or `slimemold X.Y.Z+COMMIT` | The watchdog cannot judge, and alerts |
| `slimemold health --json` | 0 every job healthy, 1 at least one job unhealthy, 2 health unavailable | One health document for 0 or 1, one error document for 2 | The watchdog cannot judge, and alerts |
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

`slimemold health --json` reports clock jobs from Slime Mold's run history, and restart deadlines from its pending and fired journal.

```json
{
  "schema_version": 1,
  "version": "0.2.0",
  "generated_at": 1800000900,
  "status": "ok",
  "warnings": [],
  "latest_pause": null,
  "restart_misses": [],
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
      "unobserved_slots": [],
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
| `status` | string, optional | `ok` means the report was produced, not that every job is healthy. Older version-1 documents may omit it |
| `warnings` | array of strings, optional | Evidence that was missing, withheld or unreadable. An unfinished run has no observed finish, not a guessed exit status |
| `latest_pause` | object, optional | The latest applied clock hold observed in the last 24 hours, or null. Contains `at` (integer), `job` (`clock-tick` or `clock-nudge`), `decision` (`paused` for a confirmed marker or `unavailable` when the marker could not be verified), and `reason` (string or null). This describes an observation, not the current marker or a pause interval |
| `restart_misses` | array, optional | Confirmed overdue pending restarts, separately from clock jobs. Each entry has `agent` (string), `due_at` (scheduled Unix second) and `deadline_at` (Unix second when recovery ended). Empty when none are confirmed, null if the whole observation was unavailable or withheld. Warnings name incomplete evidence |
| `jobs` | array | One entry per clock job; never empty |
| `jobs[].name` | string | The job's name, unique in the document |
| `jobs[].expected_interval_secs` | integer, optional | How often the job is meant to run (default `300`; on supervised installs reflects configured `[jobs.tick] interval_secs` when `clock-service.toml` is readable) |
| `jobs[].last_run_at` | integer, optional | When the job last started |
| `jobs[].last_success_at` | integer, optional | When the job last finished without error |
| `jobs[].last_error` | object, optional | The latest failure Slime Mold recorded: `at` (integer) and `message` (string) |
| `jobs[].launchd_last_exit` | integer, optional | The last exit status launchd reports for the job's LaunchAgent; 0 is success. It belongs to the run that started at `last_run_at`. Under a supervised clock LaunchAgent, this is `null` because launchd's exit status belongs to the long-running supervisor rather than an individual run |
| `jobs[].failed_runs` | array, optional | Every run in the 24 hours before `generated_at` that ended with a non-zero exit status, from Slime Mold's own job-run records (and, when supervised, the supervisor's bounded 24-hour `recent_failures` history for non-zero exits, timeouts, drain kills, or start failures absent from run history): `started_at` (integer) and `exit` (integer). It catches a failure that a later successful run hides from `launchd_last_exit` |
| `jobs[].missed_slots` | array of integers | Due times of confirmed misses. Always empty for `clock-tick` and `clock-nudge`: a history gap cannot establish a miss |
| `jobs[].unobserved_slots` | array of integers, optional | Times in the last 24 hours with neither a recorded start nor a recorded hold. A hold covers its own observation only. The watchdog does not count these gaps as misses |
| `jobs[].healthy` | boolean | Slime Mold's own judgement of the job |
| `jobs[].reason` | string, optional | Why the job is unhealthy; set whenever `healthy` is false |
| `supervisor` | object, optional | Present when a supervised clock LaunchAgent is observed; omitted on legacy wrapper installs. Older version-1 readers ignore it. Contains `pid`, `started_at`, `updated_at`, `launchd_state`, `launchd_last_exit`, `startup_error` (`at` and `message`, or `null`), `config_error` (`at` and `message`, or `null` when a live `clock-service.toml` change was invalid or untrusted), `conflict_error` (`at` and `message`, or `null` when a conflicting LaunchAgent is detected while running), `held_lanes` (array of lane names waiting on an existing per-lane lock), and `jobs` (per-lane/step snapshots with `running`, `pid`, `last_started_at`, `last_finished_at`, `last_duration_secs`, `last_exit`, `last_status`, `restarts`). An active `startup_error`, an active `conflict_error`, or multiple matching installed clock plists also appear in `warnings` and mark `clock-tick` unhealthy; an active `config_error` or non-empty `held_lanes` appears in `warnings` while unaffected lanes keep running |

### Restart deadlines

A restart is issued when its journal names the old session and a stored notice. It counts as missed at or after the recovery deadline, 30 minutes after the slot window closes, if the issued record is still pending and no matching fired entry exists. A fired entry must name the slot's target minute and a session. Only retained journal entries with a deadline in the last 24 hours count. A pending launch, an unissued restart or a gap alone provides no such evidence. Ambiguous local times and unreadable or contradictory records produce warnings and withhold the affected evidence.

An applied clock hold observed during the slot or its recovery window withholds that restart's evidence, even when the hold is older than 24 hours and the recovery deadline is still in view. If the installed start check holds work now, the report withholds all current restart misses. A hold does not establish a pause interval; the watchdog uses its own observed pause spans when judging.

This field is diagnostic. It does not populate any clock job's `missed_slots`, change health's exit code or enter the watchdog's deploy failure counters. Older version-1 readers can ignore it.

### Health error document

On exit 2, the health command returns `schema_version`, `version`, `commit` and `generated_at` as above, `status: "error"`, `warnings`, and an `error` object with string fields `code` and `message`. It cannot report `jobs`. An inaccessible, unreadable or unsupported history has code `store_unreadable`. A history that is confirmed absent still returns an unhealthy report with a warning and exit 1.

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
| `findings[].reason` | string | `duplicate`: another recorded launch has the verified live binding. `unbound`: there is no binding or the binding failed. `ended`: the native process's exit was recorded and verified, yet another process from that launch is still live. `finished`: a dispatched worker's task is finished and its processes still run, at least six hours after its lead accepted the work. When no acceptance is recorded, the time counts from its latest start or its readiness deadline, whichever is later. A reader must tolerate new reasons |
| `findings[].task`, `lead` | strings | Only with `finished`: the worker's task as `project/task`, and the agent that dispatched it |
| `findings[].finish_receipt` | string | Only with `finished`: the receipt for `slimemold spore close` |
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
| `config_parses` | Slime Mold's config, the policy in `/etc/slimemold/clock.toml`, and any installed `recipients.toml` load without error. When the discovered LaunchAgent is supervised, the protected `clock-service.toml` it uses also loads without error. An absent recipient list passes as `not set up` when neither the sync config nor the installed rules manifest expects one and there is no sign of clock setup. Otherwise the policy or the installed recipient file must provide a list. |
| `store_opens` | The job-run store in the state directory is readable and writable, or it is absent and can be created. |
| `jobs_loaded` | Launchd has loaded the clock LaunchAgent, or a confirmed pause explains an unloaded job. If no LaunchAgent is found and there is no sign of clock setup, the check passes as `not set up`. |

Signs of clock setup include an explicit `--launchd-label`, a discovered LaunchAgent or an error
looking for one, an administrator policy with `clock_recipients` or one that cannot be read or parsed,
a system or user `clock-service.toml`, and a recorded service run. An unreadable history or an invalid
run-start also counts as evidence. A valid policy with only `pause_marker` and runs made by hand do
not require a clock. A missing administrator policy still fails `config_parses`.

History pruning keeps the latest service start for each watched job past the ordinary retention
window. A LaunchAgent deleted before its first run can appear as `not set up` if it left no other
trace.

## How the watchdog reads the results

- **The deploy.** A deploy starts when the watchdog first reads a version from `--version` that differs from the last one it saw. Its window starts then, which can be up to one poll interval after the install; a failure between the install and that first poll is not counted.
- **Self-check.** It runs at the first poll that sees the version, within `selfcheck_deadline_secs`. A self-check passes only when the document's `schema_version` is known, its `version` equals the one `--version` printed, every check passes and the command exited 0. A self-check that cannot start, times out, exits with a code other than 0 or 1, prints no valid document, reports no checks or reports a failed check is a failure. A schema version the watchdog does not know, or a `version` that differs from `--version`, means it cannot judge; it runs the self-check again at the next poll.
- **Health.** In the health window after a deploy, the watchdog counts two kinds of failure from the health documents it collects: a run that started after the deploy and ended non-zero, from `launchd_last_exit` or `failed_runs`, and a missed slot due after the deploy. A run counts once by its job and `started_at`, however many documents or sources report it, and each slot counts once. A health document from another version than the one being judged, one with no jobs, or one it cannot read means it cannot judge. An exit-2 error document from this version tells the watchdog why it cannot judge; it provides no run or slot evidence. A job reported unhealthy for any other reason raises an alert without counting as a failed check, and so does one whose last success is more than two of its intervals old. After the window the watchdog goes on reading health at every poll until the next version: an unhealthy job, a restart miss or an unreadable report still alerts, and the verdict stays.
- **Restart misses.** An overdue steward restart whose recovery deadline falls after the deploy began, in the last 24 hours and outside a known pause is an alert, not evidence that the deploy failed. Health diagnostics are reported independently of the deploy verdict; an earlier failed check does not hide a new restart miss or unreadable report.
- **Builds from a commit.** Each commit build is judged like a release, but its version does not identify an install directory. Builds of one release have no order among themselves; for a legacy pin, a build counts as its release.
- **Pauses.** While the pause marker exists the watchdog runs neither command. Runs that started and slots that fell due while it existed do not count, and the window is extended by the time it existed.
- **Rollback.** Failed checks are evidence to investigate, not proof that the deploy caused the failure. The watchdog can report its last known good version, but it never runs a rollback or pins a version. This applies to every build and does not change on resume. On the Studio, diagnose and repair first. If a rollback is still needed, it is manual and requires the administrator's explicit approval.

## Pause marker

The watchdog's kill switch writes a pause marker file. While it exists, Slime Mold starts no autonomous work: `tick --as-clock` refuses to run and exits 0, which is not a run and not a failure. Interactive commands a person runs keep working. The one thing a service tick still does while it exists is a shutdown the marker itself asks for (see Shutdown request).

- **Where.** Slime Mold and the watchdog both read the marker's path only from the `pause_marker` key of `/etc/slimemold/clock.toml`, which the administrator owns, so the two cannot disagree. No other config, environment variable or argument can set or override it.
- **Who writes it.** The watchdog's service user or another command of the administrator's, such as [`slimemold-fleet`](../watchdog/README.md#stop-and-start-the-fleet), in a directory the shared user cannot write. The file holds one JSON object with `by` (who paused), `at` (integer time) and `reason` (string or `null`). To know whether it is paused, Slime Mold needs only to test that the path exists; it reads the content only for a shutdown request (below). Fields the watchdog does not know are ignored by it, and a marker written by other means keeps `by`, `at` and `reason` so that the watchdog can read it.
- **Failing closed.** With `pause_marker` set, Slime Mold treats autonomous work as paused, and reports why, when the marker's directory is missing, is not a directory, or is writable by the shared user, group or others, and when the path exists as anything at all, a symlink included. Without `pause_marker` the kill switch is not installed and nothing is paused.
- **Self-check.** `jobs_loaded` passes for a LaunchAgent the kill switch booted out while the marker exists.
- **Shutdown request.** A marker may also ask for the fleet's sessions to be shut down. It is then the object above with two fields added: `request` with the value `"shutdown"`, and `id`, 32 lowercase hexadecimal digits, new for each request. `at` is when that marker was written, and the request counts from it. While the marker exists, each `tick --as-clock --apply` asks every bound session on the clock's [recipient list](user/configuration-files.md#recipientstoml) to save and exit, as `cycle shutdown` does, for up to 12 hours after `at`. It ends no session and starts none. Slime Mold acts on a request only when the marker is a regular file of at most 4096 bytes that the shared user can read, does not own and cannot write, and that neither group nor others can write; a marker that mentions a request and fails this is reported and asks for nothing, and so is any marker the shared user cannot read, since Slime Mold cannot tell whether it asks. A marker without `request` is a pause and nothing more. The request is part of the marker: removing the marker stops the asking, though a session already asked may still act on its notice. The watchdog writes no request and ignores these fields. Where its pause commands boot out the clock's LaunchAgent, no tick runs to serve one, so a request needs a pause set by other means that leaves the clock loaded. What Slime Mold records about a request is written by the shared user and is not evidence for anyone else that the sessions have ended.
- **Until boot.** A marker with `until` set to `"boot"` is a pause its writer meant to last until the next boot. The field is optional, and only the command that owns the marker acts on it: `slimemold-fleet boot` lifts such a pause when it clearly predates the boot. To the clock and the watchdog such a marker is a pause like any other: neither lifts it at a boot.
- Clearing the marker is up to whoever writes it, such as the watchdog's `resume` or `slimemold-fleet start`; the clock never removes it.
