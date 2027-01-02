# Health, history and the watchdog

> [!WARNING]
> Slime Mold is pre-alpha. It runs on one Mac today, and commands, files and formats change without
> notice. Follow this page to try it out, not to depend on it.

At the end of this page you can answer three questions: whether everything is working (`selfcheck`,
`health`, `status`), what happened when something failed (`log`, `trace`), and who notices when the
clock itself stops (the deploy watchdog and `slimemold-fleet`). Reading status, history, health and
self-check changes nothing on disk and stops no agent.

The first half is the guide. Complete field tables, exit codes, retention rules and watchdog
details are in [In full](#in-full).

1. [Is everything all right?](#1-is-everything-all-right)
2. [What happened?](#2-what-happened)
3. [Who notices when the clock itself is dead?](#3-who-notices-when-the-clock-itself-is-dead)
4. [Undo](#undo)

**You need:**

- the setup from steps 1 to 6 of [Getting started](getting-started.md), with `~/first-fleet` in
  place and `slimemold` on your `PATH`;
- for section 3 (the watchdog or `slimemold-fleet`): administrator access (`sudo`), a Rust
  toolchain to build from source, and your own alert command if you do not use `stagedoor`.

You type the inspection commands yourself (an agent can also run `selfcheck`, `health`, `status`,
`log` and `trace`, since they are read-only). Only an administrator runs `watchdog pause`/`resume`/
`clear-pin` or `slimemold-fleet`.

> [!NOTE]
> These parts were tried on macOS with Slime Mold `0.6.2+c0f6eb8c0251` in an empty throwaway home:
>
> - `slimemold selfcheck --json` and `slimemold health --json` with no run history yet, after a
>   manual `tick --apply` (`due: 0`), and against a synthetic service run;
> - `slimemold log --json`, `slimemold status --json`, and `slimemold trace` (unknown ID and
>   synthetic `slot:` trigger).
>
> These parts were **not** run:
>
> - `watchdog`, its kill switch (`pause`, `resume`, `status`, `clear-pin`), and `slimemold-fleet`
>   (outside the crate's own tests), because they can stop every agent on the machine — everything
>   in section 3 and [Watchdog and `slimemold-fleet` in full](#watchdog-and-slimemold-fleet-in-full)
>   comes from `watchdog/README.md`, `watchdog/src/` and `docs/health-contract.md`;
> - `slimemold health` and `slimemold selfcheck` against a loaded LaunchAgent or supervised clock
>   (`supervisor` fields, `launchd_last_exit`, `restart_misses`), and `trace` links against live
>   Bellhop/Callboard JSONL trace files.

## 1. Is everything all right?

When in doubt, run one command:

```sh
slimemold health --json --state-dir ~/.local/state/slimemold/clock | python3 -m json.tool
```

A good result exits `0` with `"healthy": true` on both `clock-tick` and `clock-nudge`, empty
`failed_runs`, empty `restart_misses`, and no `leftover_sessions.findings`. Each command below
prints a single line of JSON; pipe it through `| python3 -m json.tool` to read it (with the pipe,
the shell reports `python3`'s exit code, not Slime Mold's, so run the command without the pipe when
checking the exit code). The outputs on this page are formatted and shortened, with `…` where fields
are left out.

Three read-only commands check the fleet from bottom to top:

| Command | Question it answers | Exit codes |
| --- | --- | --- |
| `slimemold selfcheck --json` | Can this install do its work right now? | `0` all pass, `1` at least one failed |
| `slimemold health --json` | Are the clock jobs running and succeeding? | `0` all healthy, `1` unhealthy, `2` history unreadable |
| `slimemold status --json` | What triggers ran recently, and what last touched each agent? | `0` ok, `2` history unreadable |

### Check the install with `selfcheck`

```sh
slimemold selfcheck --json \
  --config ~/.config/slimemold/config.toml \
  --state-dir ~/.local/state/slimemold/clock | python3 -m json.tool
```

With the pause policy and example config from [Getting started](getting-started.md) and no
recipient list or clock service set up, `selfcheck` exits `0`:

```json
{
  "schema_version": 1,
  "version": "0.6.2",
  "commit": null,
  "generated_at": 1800000060,
  "checks": [
    { "name": "binary_starts", "pass": true, "message": "slimemold 0.6.2" },
    { "name": "config_parses", "pass": true, "message": "config and service policy loaded; recipients not set up" },
    { "name": "store_opens", "pass": true, "message": "no run history yet; it can be created" },
    { "name": "jobs_loaded", "pass": true, "message": "clock not set up" }
  ]
}
```

Running `tick --apply` by hand does not change those two results. Once there is evidence of clock
setup, such as a service run or `clock-service.toml`, a missing LaunchAgent fails the check.

What to do when a check fails:

- `config_parses`: fix the syntax or missing file named in `message` (`config.toml`,
  `/etc/slimemold/clock.toml`, `recipients.toml`, or `/etc/slimemold/clock-service.toml`). If it
  reports `recipients.toml: missing, and the administrator's policy has no list`, either add
  `clock_recipients = ["gardener"]` to `/etc/slimemold/clock.toml` (as in section 3) or install
  `rules/recipients.toml` (see [Configuration files](configuration-files.md#recipientstoml)).
- `store_opens`: check permissions on `~/.local/state/slimemold/clock/history.sqlite3` (must be a
  regular rollback-journal SQLite file, not a symlink or WAL database). Before any run history exists,
  it reports `no run history yet; it can be created`; afterwards it reports `run history is readable
  and writable by this user`. If it says there is an unfinished write, let the next clock run
  recover it.
- `jobs_loaded`: load the clock LaunchAgent (see
  [Schedules and the clock](schedules-and-the-clock.md#4-run-the-clock-as-a-service)),
  or pass
  `--launchd-label` with the label of your plist in `~/Library/LaunchAgents` or
  `/Library/LaunchAgents` (ending in `.slimemold-clock` or `.slimemold-tick`). While paused with a
  valid marker in a protected directory, an unloaded LaunchAgent still passes.

### Check the clock jobs with `health`

```sh
slimemold health --json --state-dir ~/.local/state/slimemold/clock | python3 -m json.tool
```

Before any service run has happened (even after a manual `tick --apply`), `health` exits `1`:

```json
{
  "status": "ok",
  "warnings": ["launchd evidence unavailable: clock LaunchAgent not configured; pass --launchd-label"],
  "latest_pause": null,
  "jobs": [
    { "name": "clock-tick", "healthy": false, "reason": "no run recorded", "failed_runs": [], "…": "…" },
    { "name": "clock-nudge", "healthy": false, "reason": "no run recorded", "failed_runs": [], "…": "…" }
  ],
  "restart_misses": [],
  "leftover_sessions": { "status": "unavailable", "issues": ["launch_records_unavailable"], "findings": [] },
  "…": "…"
}
```

Manual `tick --apply` runs never count toward `clock-tick` or `clock-nudge` health; only clock
service runs (`service: true`) do.

Note one important trap: if a recent service run succeeded within two intervals (default `600`
seconds) and then the very next run failed while `launchd_last_exit` is `null`, `health` still
marks the job `"healthy": true`:

```json
{
  "name": "clock-tick",
  "last_success_at": 1798743648,
  "last_error": { "at": 1798743654, "message": "bellhop unreachable" },
  "launchd_last_exit": null,
  "failed_runs": [{ "started_at": 1798743652, "exit": 1 }],
  "healthy": true,
  "reason": null,
  "…": "…"
}
```

Always check `failed_runs`, `last_error`, `warnings`, `restart_misses` and `leftover_sessions`,
not just `"healthy"`.

What to do about each finding:

- `no run recorded` or `no successful run for ... seconds`: check `slimemold clock status`,
  `launchctl print user/$(id -u)/<label>` (for the default `session_type = "Background"`, or
  `gui/$(id -u)/<label>` if you set `session_type = "Aqua"`; your plist label ending in
  `.slimemold-clock` or `.slimemold-tick`), and whether the fleet is paused (`latest_pause` shows
  the most recent hold in the last 24 hours).
- `failed_runs` non-empty or `last_error` set: run `slimemold log --json` (section 2) to read the
  error event.
- `unobserved_slots` non-empty: a gap where neither a run nor a pause was recorded. Treat it as
  unknown (for example the machine slept or the LaunchAgent was unloaded), not proof of a crash.
- `restart_misses` non-empty: a scheduled restart stayed pending past its 30-minute recovery
  window; check the named agent and `slimemold cycle status`.
- `leftover_sessions.status` is `"unavailable"` with `"launch_records_unavailable"`: normal before
  any agent has launched with a launch record; once agents run, check `leftover_sessions.findings`.
- `leftover_sessions.findings` non-empty: check the reported PIDs and launch records. For a
  `finished` spore, its lead runs `slimemold spore close <finish_receipt>` using the
  `finish_receipt` field printed inside that finding (see
  [Spores and levels](spores-and-levels.md)).
- Exit `2` with `store_unreadable`: `history.sqlite3` is missing permissions, corrupt, a symlink,
  a WAL database, or from an unknown schema version.

### Check recent triggers with `status`

```sh
slimemold status --json --state-dir ~/.local/state/slimemold/clock | python3 -m json.tool
```

```json
{
  "status": "ok",
  "agents": [
    { "agent": "gardener", "phase": null, "session_id": null, "last_trigger_id": "slot:gardener__20261231-0900", "…": "…" }
  ],
  "triggers": [
    { "id": "slot:gardener__20261231-0900", "kind": "schedule", "source": "clock", "target": "gardener", "actions": ["event:6", "event:8"], "…": "…" }
  ],
  "warnings": ["Live session state is not part of this report; use `slimemold sessions`"],
  "…": "…"
}
```

Before the history file exists, `agents` and `triggers` are empty and `warnings` contains
`no run history yet`. An initialized history with no relevant events (including after a
`due: 0` `tick --apply`) has empty lists and warnings. Once a trigger is recorded, `phase` and `session_id` stay `null`
because `slimemold status` reports only recorded history and warns that live session state is not
part of the report; use `bellhop agents` or `slimemold sessions` for live state.

## 2. What happened?

Use `slimemold log --json` to read the 50 newest observations, then `slimemold trace` to follow one
`trigger_id` through every event it caused. (A `due: 0` `tick --apply` logs `trigger_id: null`;
the example below uses a synthetic failed service run.)

If the history file is absent, `log` exits 0 with empty `entries` and the warning
`no run history yet`. `trace` exits 2 with `trigger_not_found` and the message `no run history yet`.
An unreadable history file gives exit 2 and `store_unreadable` for all three commands.

```sh
slimemold log --json --state-dir ~/.local/state/slimemold/clock --limit 3 | python3 -m json.tool
```

```json
{
  "status": "ok",
  "entries": [
    { "id": "event:5", "trigger_id": "slot:gardener__20261231-0900", "action": "run-finish", "outcome": "failed", "exit": 1, "…": "…" },
    { "id": "event:4", "trigger_id": "slot:gardener__20261231-0900", "action": "tick", "outcome": "error", "detail": "bellhop unreachable", "…": "…" },
    { "id": "event:3", "trigger_id": "slot:gardener__20261231-0900", "action": "run-start", "outcome": "started", "job": "clock-tick", "…": "…" }
  ],
  "next_before": "event:3",
  "…": "…"
}
```

To keep paging backward, pass `--before event:3` (and keep the same `--since <unix-second>` if
you used one). A `null` `next_before` means you reached the end.

Now follow `slot:gardener__20261231-0900` oldest first:

```sh
slimemold trace slot:gardener__20261231-0900 --json --state-dir ~/.local/state/slimemold/clock | python3 -m json.tool
```

```json
{
  "status": "ok",
  "trigger": { "id": "slot:gardener__20261231-0900", "kind": "schedule", "source": "clock", "target": "gardener", "actions": ["event:3", "event:4", "event:5"], "…": "…" },
  "actions": [
    { "id": "event:3", "action": "run-start", "outcome": "started", "job": "clock-tick", "…": "…" },
    { "id": "event:4", "action": "tick", "outcome": "error", "detail": "bellhop unreachable", "…": "…" },
    { "id": "event:5", "action": "run-finish", "outcome": "failed", "exit": 1, "duration_ms": 2000, "…": "…" }
  ],
  "links": { "bellhop_session_ids": [], "bellhop_message_ids": [], "callboard_message_ids": [] },
  "…": "…"
}
```

`links` joins matching Bellhop and Callboard message IDs from their retained JSONL trace files.
If an ID does not exist in history, `trace` exits `2` with `trigger_not_found`:

```json
{
  "status": "error",
  "error": { "code": "trigger_not_found", "message": "No observations for trigger slot:gardener__20261231-0900" },
  "…": "…"
}
```

**If `links` has `null` lists and a warning,** the retained Bellhop or Callboard trace file is
missing, the event has rotated out of the retained trace file, or the file is larger than 8 MiB.
Notice `--state-dir` changes only Slime Mold's history path, not where Bellhop or Callboard traces
are read from.

## 3. Who notices when the clock itself is dead?

A stopped clock sends no alerts. That job belongs to the **deploy watchdog** (`watchdog/`), a
separate small Rust binary that runs outside the agents' reach:

- **What it is:** a LaunchDaemon running as its own hidden `_watchdog` user from root-owned paths,
  with no network access and no credentials. Every 5 minutes it calls only `slimemold --version`,
  `slimemold health --json` and `slimemold selfcheck --json` (see
  [health contract](../health-contract.md)).
- **What it notices:** a new version that fails `selfcheck` or hits failed runs in its health
  window, any unhealthy job or missed restart afterwards (even when the clock stops completely), or
  a command that cannot run or returns an unknown schema. It **never** rolls back or pins a version
  automatically; rollback is always manual after a person has approved it.
- **What it needs:**
  1. a hidden `_watchdog` user and group;
  2. root-owned directories and binary built from `watchdog/` (`cargo build --release --locked`);
  3. `/etc/slimemold/clock.toml` with `pause_marker` (and `clock_recipients` if you do not use
     `rules/recipients.toml`);
  4. `/etc/watchdog/config.toml`;
  5. `/etc/sudoers.d/watchdog` allowing `_watchdog` to run the three read-only commands (plus
     `launchctl` if the watchdog itself pauses and resumes the clock);
  6. a root-owned `commands.alert` executable (note: its contract is **one JSON object on stdin**,
     different from Slime Mold's `SLIMEMOLD_ALERT_COMMAND`);
  7. a LaunchDaemon (`watchdog/launchd/com.nielsmadan.watchdog.plist`).

These three files from [`examples/unattended`](../../examples/unattended) show a complete
unattended setup layered on `first-fleet` (replace `example` and `501` with your fleet user and
UID):

`/etc/slimemold/clock.toml` ([`etc/clock.toml`](../../examples/unattended/etc/clock.toml)):

```toml
clock_recipients = ["gardener"]
pause_marker = "/var/db/watchdog/paused"
```

`/etc/slimemold/clock-service.toml`
([`etc/clock-service.toml`](../../examples/unattended/etc/clock-service.toml)):

```toml
path = ["/opt/example/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
alert_command = "/opt/example/bin/alert-to-file"

[jobs.tick]
interval_secs = 300
timeout_secs = 1800

[jobs.nudge]
timeout_secs = 300

[jobs.resources]
interval_secs = 60
timeout_secs = 45
nice = 5
low_priority_io = true

[jobs.waiting]
enabled = false
```

`/etc/watchdog/config.toml` ([`etc/watchdog.toml`](../../examples/unattended/etc/watchdog.toml)):

```toml
state_dir = "/var/db/watchdog"
clock_policy = "/etc/slimemold/clock.toml"

poll_interval_secs = 300
command_timeout_secs = 120
selfcheck_deadline_secs = 300
window_secs = 86400
failed_runs_for_rollback = 1
missed_slots_for_rollback = 1

[commands]
version = ["/usr/bin/sudo", "-n", "-H", "-u", "example", "/opt/example/bin/slimemold", "--version"]
health = ["/usr/bin/sudo", "-n", "-H", "-u", "example", "/opt/example/bin/slimemold", "health", "--json"]
selfcheck = ["/usr/bin/sudo", "-n", "-H", "-u", "example", "/opt/example/bin/slimemold", "selfcheck", "--json"]
alert = ["/usr/local/libexec/watchdog/alert"]
pause = [["/usr/bin/sudo", "-n", "/bin/launchctl", "bootout", "user/501/org.example.slimemold-clock"]]
resume = [["/usr/bin/sudo", "-n", "/bin/launchctl", "bootstrap", "user/501", "/Library/LaunchAgents/org.example.slimemold-clock.plist"]]
```

The `pause` and `resume` examples above match the default `session_type = "Background"`. Use
`gui/501` instead of `user/501` if you set `session_type = "Aqua"`.

**What the watchdog can stop — and how to undo it** (run by an administrator):

```sh
sudo -u _watchdog /usr/local/libexec/watchdog/watchdog pause --reason "checking a deploy"
sudo -u _watchdog /usr/local/libexec/watchdog/watchdog status
sudo -u _watchdog /usr/local/libexec/watchdog/watchdog resume
```

`pause` writes the pause marker and runs `commands.pause` (here booting out the clock LaunchAgent).
`resume` removes the marker and runs `commands.resume`. To stop and ask running agents to save and
exit too, use `slimemold-fleet` (a second binary in `watchdog/` that works without the watchdog
daemon, using a root-owned marker directory instead):

```sh
sudo slimemold-fleet stop "moving the machine"
sudo slimemold-fleet start
```

When using `slimemold-fleet`, omit `pause` and `resume` from `/etc/watchdog/config.toml` and point
`pause_marker` to a root-owned directory (see [`watchdog/README.md`](../../watchdog/README.md)).

### What is missing if you only have Slime Mold

Be aware of four gaps when running Slime Mold by itself:

1. **No dead-clock alert:** without the watchdog (or an external cron checking `slimemold health`),
   nothing tells you when the clock stops running.
2. **Not packaged yet:** the watchdog and `slimemold-fleet` have no Homebrew formula or release
   tarball yet. You build them from a reviewed commit with Rust (`cargo build --release --locked`).
3. **Administrator setup required:** creating `_watchdog`, `/etc/sudoers.d/watchdog`, root-owned
   directories and the LaunchDaemon are manual admin steps.
4. **No built-in alert gateway for the watchdog:** you must supply your own `commands.alert`
   executable that reads one JSON object on stdin and exits `0` once accepted.

## Undo

Reading `selfcheck`, `health`, `status`, `log` and `trace` leaves nothing behind.

If you installed the watchdog (administrator steps — remove only what you created, and lift any
pause first so the clock is not left stopped):

```sh
sudo -u _watchdog /usr/local/libexec/watchdog/watchdog resume
sudo launchctl bootout system/com.nielsmadan.watchdog
sudo rm -f /Library/LaunchDaemons/com.nielsmadan.watchdog.plist
sudo rm -f /etc/sudoers.d/watchdog /etc/watchdog/config.toml
```

Do not remove `/etc/slimemold/clock.toml` if Slime Mold still uses it; edit out only the
`pause_marker` line if you no longer want a kill switch. Keep `/var/db/watchdog` if you want its
history.

---

## In full

Complete reference facts from the implementation, `docs/health-contract.md` and `watchdog/`.

### Run history in full

Every applied `tick` and `nudge` appends to `~/.local/state/slimemold/clock/history.sqlite3`.
`cycle shutdown` appends `cycle-forced` events for forced ends, and `attach` appends
`attach-start` events when starting an agent. Previews write nothing.

Table `events`:

| Column | Meaning |
| --- | --- |
| `seq` | Insertion order (never reused after pruning) |
| `at` | UTC Unix second the row was observed |
| `run_id` | `run_` plus 16 hex digits per command invocation |
| `trigger_id` | `slot:<key>` for scheduled slots, `nudge:<agent>__<sec>-<hex8>` for sent nudges, or `null` |
| `kind` | `run-start`, `event` or `run-finish` |
| `body` | JSON object (`event` matches printed line; `run-finish` carries `exit` and `duration_ms`) |

- **Contention:** writes wait in memory if the store is locked, up to 5 seconds per write (not
  total across queued writes). A process killed while its `run-start` waits in memory leaves no
  row, so a gap means "unobserved", not "did not run".
- **Held service apply:** writes a standalone `event` row with no `run-start` or `run-finish`.
- **Unfinished runs:** a `run-start` without `run-finish` was interrupted; health never guesses its
  exit status.
- **Pruning (after each `nudge --as-clock --apply`):**
  - `history.sqlite3`: 30 days, up to 200 whole runs per nudge (keeps the latest start, success and
    failure of each service job however old). Errors log `prune-history` without changing exit code.
  - `launches/`: 30 days after `ended_at` with all recorded PID/start pairs gone, up to 200 per
    nudge. Skips the entire directory above **8,192** entries (including non-record files). Errors
    log `prune-launches`. The same pass removes up to 200 notes in `spore-start-notes/`
    that are over 30 days old and have no remaining launch records for their attempt.
  - `child-runs/`: 30 days after mtime (if processes gone or no launch record), up to 200 per nudge.
    Errors log `prune-child-runs`.
  - `cleanup-runs/`: 90 days, up to 200 per nudge. Errors log `prune-cleanup-runs`.
- **Schema:** `PRAGMA user_version = 1`. Unknown schema or unreadable store leaves the file intact,
  logs a `store` error on stderr, and exits `1`.

See [Commands](commands.md#health).

### Querying `log`, `status` and `trace` in full

All three open `history.sqlite3` read-only, accept `--json` (always on) and `--state-dir PATH`,
and exit `2` with `{"schema_version": 1, "status": "error", "error": {"code": ..., "message": ...}}`
if the store or cursor cannot be read.

- **`log`:** `--limit 1..200` (default `50`), `--since <unix-second>` (inclusive lower bound),
  `--before <event-id>` (exclusive cursor from `next_before`). Ordered by `at DESC, seq DESC`.
  Outcome classes: `ok`, `pending`, `error`, `skipped` (unknown outcomes keep their spelling as
  `pending`). Poll events also include `repo`, `number`, `finding`, `task`, `attempt`, `worker`,
  `runs` when recorded; `pace-move`, `provider-request`, and `restart-request` add their own fields
  (`restart-request` adds `by`, `ending`, and `target` for one agent).
- **`status`:** `--limit 1..200` (default `50`) recent triggers plus latest trigger per observed
  agent. Live `phase` and `session_id` stay `null` with a warning because `slimemold status` does
  not yet query Bellhop's read-only inventory.
- **`trace <id>`:** oldest-first observations across all runs. Unknown ID exits `2` with
  `trigger_not_found`; unreadable-only rows return `trigger_unreadable`. Joins current and `.1`
  JSONL traces under `$XDG_STATE_HOME/bellhop/trace.jsonl` and
  `$XDG_DATA_HOME/callboard/trace.jsonl` (max 8 MiB per file). Missing or rotated files set the
  affected `links` list to `null` with a warning; a sent nudge with no recorded Callboard receipt
  also returns `callboard_message_ids: null` with a warning.

See [Commands](commands.md#log), [Commands](commands.md#status) and [Commands](commands.md#trace).

### Health and self-check documents in full

- **`slimemold health --json [--state-dir PATH] [--launchd-label LABEL]`:**
  - Exit `0`: every job healthy. Exit `1`: at least one job unhealthy. Exit `2`: error document
    (`store_unreadable`, no `jobs`). Absent history returns exit `1` with warning `no run history yet`.
  - Jobs: `clock-tick` and `clock-nudge`, default `expected_interval_secs = 300` (reflects
    `[jobs.tick] interval_secs` under supervised installs).
  - Healthy means a finished service run with exit `0` within `2 × expected_interval_secs` and,
    for `clock-tick`, `launchd_last_exit` is `0` or `null`.
  - `launchd_last_exit` is reported on legacy wrapper installs only when launchd says the job is
    not running, no pause occurred since the tick started, all later runs finished, and the exit
    code matches the tick. Under a supervised clock LaunchAgent it is `null`.
  - `supervisor` (present on supervised installs): `pid`, `started_at`, `updated_at`,
    `launchd_state`, `launchd_last_exit`, `startup_error`, `config_error`, `conflict_error`,
    `held_lanes`, and per-lane `jobs` snapshots. An active `conflict_error` or multiple matching
    clock plists mark `clock-tick` unhealthy; an active `startup_error` does so unless a healthy
    service success occurred after it (while launchd is `running` and recent).
  - `failed_runs`: non-zero runs in the last 24 hours (including supervisor `recent_failures`).
  - `unobserved_slots`: `expected_interval_secs` intervals (default 300s) in the last 24 hours with
    neither run start nor pause. `missed_slots` is always empty for clock jobs.
  - `latest_pause`: latest applied hold in the last 24 hours (`paused` or `unavailable`); does not
    mean paused right now.
  - `restart_misses`: issued restarts still pending 30 minutes after the slot window closed
    (diagnostic only; never changes exit code or deploy counters).
  - `leftover_sessions`: omitted when `--state-dir` differs from `$XDG_STATE_HOME/slimemold/clock`.
    Status is `ok`, `partial` or `unavailable`. Findings carry `reason` (`duplicate`, `unbound`,
    `ended`, or `finished` after 6 hours) and verified `pid` / `started_at`. Uses a 120-second
    startup grace and a private scratch copy for nonempty Bellhop WALs. Diagnostic only.
- **`slimemold selfcheck --json [--config PATH] [--state-dir PATH] [--launchd-label LABEL]`:**
  - Checks: `binary_starts`, `config_parses` (sync config, policy, recipient list, and the protected
    clock service config for a supervised LaunchAgent), `store_opens` (regular rollback-journal
    SQLite file, never switches mode, fails on unfinished write), and `jobs_loaded` (the clock job
    is loaded or a confirmed pause explains why it is unloaded). The config and job checks can
    pass as `not set up` when the optional recipient list and clock have no signs of setup.
  - Checks nothing about actual message delivery.

See [`docs/health-contract.md`](../health-contract.md).

### Watchdog and `slimemold-fleet` in full

**How the watchdog judges deploys** (every `poll_interval_secs`, default `300`):

1. Runs `commands.version` (`slimemold X.Y.Z` or `X.Y.Z+COMMIT`). A new string starts a deploy.
2. Runs `commands.selfcheck` within `selfcheck_deadline_secs` (default `300`). Failed check, error
   exit, timeout or missing document is a failure; unknown schema or mismatched version retries next
   poll.
3. For `window_secs` (default `86400`), runs `commands.health` at each poll. Reaching
   `failed_runs_for_rollback` or `missed_slots_for_rollback` (default `1`, max `100`) fails the
   deploy and emits `rollback_withheld` naming `last_good` when a different `last_good` exists;
   otherwise it emits `cant_judge`. A clean window promotes the version to `last_good` (after a
   pause, waits until the clock runs again).
4. Afterwards, continues polling `health` until the next version. Unhealthy jobs, stale jobs (no
   success for more than 2 intervals; after a pause, 3 intervals) and missed restarts still alert,
   without changing `last_good` or the deploy verdict.

**Watchdog alert JSON** (sent on stdin to `commands.alert`, no args):

```json
{"schema_version": 1, "event": "rollback_withheld", "version": "0.2.0", "target": "0.1.0", "message": "0.2.0: self-check failed; rollback to 0.1.0 withheld: diagnose and repair first; operator approval required", "at": 1800000000}
```

Events: `rollback_withheld`, `rollback_failed`, `pinned_failure`, `cant_judge` (plus historical
`rollback`, `rolled_back`). Alerts whose command fails retry at the next poll.

**Watchdog CLI** (`watchdog [--config PATH] <command>`, default `/etc/watchdog/config.toml`):

- `run [--once]`, `pause [--reason TEXT]`, `resume`, `status [--json]`, `clear-pin`.
- Exit codes: `0` done, `1` nothing changed, `2` usage error, `3` marker or service change took
  effect but the operation could not complete.
- Unknown keys, symlinks, wrong ownership (must be root or watchdog user), and group/world-writable
  config or policy files (or their parent directories) are refused.
- Commands run as argv arrays with only `PATH=/usr/bin:/bin:/usr/sbin:/sbin`.

**`slimemold-fleet` CLI** (runs as root only; marker path comes only from `/etc/slimemold/clock.toml`):

- `stop [--until-boot] [REASON]` — pauses starts and writes a shutdown request (max 500-char reason,
  4,096-byte marker). Requires the clock LaunchAgent to stay loaded so its ticks serve the request.
- `start` — removes the marker, whoever wrote it.
- `boot` — for a root `RunAtLoad` job; lifts only `--until-boot` pauses older than this boot.
- `check` — checks policy and marker directory without changing anything.
- Exit codes: `0` done (including no-op), `1` refused/failed (nothing changed), `2` usage error,
  `3` change took effect but could not complete.

See [`watchdog/README.md`](../../watchdog/README.md) and
[`watchdog/config.example.toml`](../../watchdog/config.example.toml).
