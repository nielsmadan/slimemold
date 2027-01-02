# Commands

> [!WARNING]
> Slime Mold is pre-alpha. Commands, files and formats change without notice.

This page lists every `slimemold` command with its options, output (top-level `--json` fields) and
exit codes, plus who runs it. For nested JSON field types, null rules and event shapes, see
[JSON output](json-output.md). For what a command does in context, follow the guide link in its
section. For configuration files, see [Configuration files](configuration-files.md).

Global options on `slimemold` itself: `-h`/`--help`, `--version`. Most commands accept `-h`/`--help`.
Some commands always print JSON (marked "always on" or "no `--json` flag"); on `resources`, `--json`
selects compact rather than indented JSON. In a shell pipeline (`slimemold ... | python3 -m json.tool`),
the shell reports the exit code of the last program, not `slimemold`.

Some commands check who calls them, such as `cycle start`, `cycle shutdown` and `restart --apply`.
These checks catch mistakes. They are no barrier against a program that runs under the same account.
Where a command has no such check, "Who runs it" only says whom it is meant for.

## Task lookup

| What I want to do | Command | Who runs it |
| --- | --- | --- |
| Start, stop, or inspect the clock service or its plist | `slimemold clock run`, `plist`, `status` | you, or launchd |
| Write Bellhop entries, prompts, schedule and clock rules | `slimemold sync` | you |
| Guide setup or safe undo of the first small fleet | `slimemold init` | you |
| Install, switch, restore or roll back Slime Mold | `slimemold self` | you, or a deploy wrapper |
| Check whether new agent starts are allowed | `slimemold policy start-check` | you, or a program |
| Check whether the clock and install are healthy | `slimemold health`, `selfcheck` | you, or a view |
| Preview or run one clock tick or quiet-team nudge | `slimemold tick`, `nudge` | you, or the clock |
| List live or recorded sessions | `slimemold sessions` | you, or a program |
| Attach to an agent, a copy, or a side session | `slimemold attach` | you at a terminal (refuses agents when starting a stopped agent, `--fork`, or `--side`) |
| Start one configured permanent agent | `slimemold start` | Bellhop's `wake_command`, Slime Mold (for agents with `managed_start = true`), or you |
| Start a fork pane from a capture receipt | `slimemold fork start` | Slime Mold (or a tool) |
| Start an agent program from `launcher.toml` | `slimemold launch` | Bellhop, or Slime Mold |
| Render Slime Mold's Antigravity hooks | `slimemold integration export antigravity` | you, or a configuration tool |
| Ask your own bound session to exit | `slimemold exit` | an agent in its session |
| Preview the next daily digest | `slimemold digest` | you, or an agent |
| Restart one or all agents now | `slimemold restart` | you (preview: anyone; `--apply`: you at a terminal, or an agent listed in `/etc/slimemold/restart.toml` for one other agent) |
| Inspect, shut down, or restart the whole fleet | `slimemold cycle status`, `shutdown`, `start` | you (`status`: anyone; `shutdown`/`start`: you at a terminal, never an agent) |
| Hand out a task to a spore | `slimemold dispatch` | an agent in its session |
| Drive a spore through its lifecycle | `slimemold spore start`, `answer`, `claim`, `finish`, `drop`, `accept`, `close`, `retire`, `list` | lead agent, spore, or you (`list`) |
| List, inspect, run or finish scheduled/triggered jobs | `slimemold job list`, `show`, `run`, `finish` | you, clock, or job session (`finish`) |
| Register, list, show or cancel one-shot watches | `slimemold watch add`, `list`, `show`, `cancel` | a named agent in its session |
| Poll GitHub, inspect PRs, or claim/park a PR | `slimemold poll`, `pulls`, `pr claim`, `park`, `unpark` | clock, you, or an agent |
| See open work, refresh/collect/serve or answer waits | `slimemold work`, `waiting` | you, view, or clock |
| Read or refresh daily token usage | `slimemold usage report`, `refresh` | you, or the clock |
| Check subscription room, pin a level, preview moves | `slimemold pace`, `pin`, `unpin`, `move` | you, or an agent |
| Mark a provider out or back | `slimemold provider status`, `out`, `back` | you, or an agent |
| View or refresh model benchmark figures | `slimemold models`, `refresh` | you, or the clock |
| Check disk/resources, sample, or handle findings | `slimemold resources` | you, build script, clock, or monitor |
| Inspect or run disk cleanup | `slimemold cleanup run`, `report` | you, or the clock |
| Check or record repository standards | `slimemold standards`, `check`, `record` | you, or a lead agent |
| Query run history, triggers and ID links | `slimemold log`, `status`, `trace` | you, or a view |

Companion administrator command (separate Rust binary in `watchdog/`): `slimemold-fleet` writes and
removes the root-owned pause marker and shutdown requests. See [`watchdog/README.md`](../../watchdog/README.md).

## `attach`

Attach your terminal to a running session, start a stopped managed agent, open a fork copy, or open
a fresh side session beside an agent.

- **Who runs it:** you. Starting a stopped agent, `--fork`, or `--side` requires a terminal, must
  not run inside a bound agent session, and requires starts to be allowed.
- **Call:** `slimemold attach [name] [--config FILE] [--fork] [--new] [--side] [--topic TEXT]`
- **Options:** `--config` (interactive config; rejected with `--fork`, `--new` or `--side`),
  `--fork` (talk to a copy while the original runs), `--new` (with `--fork`, start a fresh fork),
  `--side` (open a fresh empty side session), `--topic` (optional topic label for `--side`). A
  project name also resolves for `--fork` and `--side`.
- **Output:** replaces this process with `tmux attach-session`; prints status lines to stdout/stderr.
  No `--json`.
- **Exit codes:** `0` (replaced by `tmux`), `1` error or cancelled menu, `2` flag misuse or refused
  by gate/lock/schedule/hold, `3` start or pane failed, `4` timed out waiting for start (150 s),
  `69` policy unavailable, `75` starts paused, `130` interrupted.
- **Guide:** [Day-to-day operation](day-to-day-operation.md#3-attach-and-leave).

## `cleanup`

Inspect or remove eligible stale worktrees, build output and scratch directories, and report past
runs.

- **Guide:** [Housekeeping](housekeeping.md#2-let-cleanup-delete-and-protect-a-folder).

### `cleanup report`

Summarize saved cleanup run records.

- **Who runs it:** you, or a view (read-only).
- **Call:** `slimemold cleanup report [--days N] [--json] [--as-clock] [--state-dir DIR]`
- **Options:** `--days` (default `14`, `1`–`90`), `--json`, `--as-clock` (forbids `--state-dir`),
  `--state-dir`.
- **Output:** `--json` top-level fields: `schema_version`, `generated_at`, `days`, `runs`,
  `deleted`, `growing`, `latest`, `problems` (errors: `event`, `status`, `error`). Text prints a
  summary of runs, deleted items, growing paths and problems.
- **Exit codes:** `0` ok, `1` error.
- **JSON schema:** [JSON output](json-output.md#cleanup).

### `cleanup run`

List or delete eligible folders according to `cleanup.toml`.

- **Who runs it:** you, or the clock service (detached after the first applied service poll at or
  after `at` in `cleanup.toml`).
- **Call:** `slimemold cleanup run [--dry-run | --apply] [--config FILE] [--json] [--as-clock] [--state-dir DIR]`
- **Options:** `--dry-run` (list only), `--apply` (delete; requires `mode = "apply"` in
  `cleanup.toml`), `--config` (interactive only), `--json`, `--as-clock` (forbids `--config` and
  `--state-dir`), `--state-dir` (interactive only). Hidden option: `--scheduled` (passed by the
  clock service to allow deletion when `mode = "apply"` without `--apply`).
- **Output:** `--json` top-level fields: `event` (`"cleanup-run"`), `status` (`"ok"`,
  `"unconfigured"`, `"busy"`, `"paused"`, `"error"`), `schema_version`, `mode`, `started_at`,
  `finished_at`, `disk_before`, `disk_after`, `deleted`, `total_deleted_bytes`, `kept`,
  `absent_targets`, `errors` (`unconfigured`/`busy`/`error` omit run fields). Under `--as-clock`
  when paused, prints a JSON pause event with `--json`, otherwise a plain line.
- **Exit codes:** `0` ok, `unconfigured`, `busy`, or paused under `--as-clock`; `1` errors in run,
  policy unavailable, invalid flags, or config error.
- **JSON schema:** [JSON output](json-output.md#cleanup).

## `clock`

Run the clock service supervisor, render its launchd plist, or inspect its status.

- **Guide:** [Schedules and the clock](schedules-and-the-clock.md#4-run-the-clock-as-a-service).

### `clock plist`

Render a macOS launchd plist for `slimemold clock run`.

- **Who runs it:** you, or an installer.
- **Call:** `slimemold clock plist --label LABEL [--config FILE] [--program PATH] [--home DIR] [--out FILE]`
- **Options:** `--label` (required; ends in `.slimemold-clock` or `.slimemold-tick`), `--config`
  (absolute `clock-service.toml`; default `/etc/slimemold/clock-service.toml`), `--program`
  (absolute `slimemold` binary), `--home` (account home for `log_dir`), `--out` (atomic write, mode
  `0644`; refuses to replace a symlink or coexist with another clock plist).
- **Output:** XML plist to stdout (when `--out` omitted) or written to `--out`; warnings to stderr.
  No `--json`.
- **Retries:** `--out` preserves the inode and modification time of an identical regular file
  owned by the writer with one link and mode `0644`. Check the job loaded by `launchd` on every
  retry. A successful render alone cannot tell you whether an earlier reload succeeded.
- **Exit codes:** `0` ok, `1` error.

### `clock run`

Run the supervised clock service loop.

- **Who runs it:** launchd (`--as-clock`), or you (interactive).
- **Call:** `slimemold clock run [--as-clock] [--config FILE] [--state-dir DIR] [--label LABEL] [--entrypoint PATH] [--pause-marker FILE] [--no-conflict-check]`
- **Options:** `--as-clock` (enforces protected `clock-service.toml`, fixed service paths and
  conflict checks; rejects `--state-dir`, `--pause-marker`, `--no-conflict-check`, `--entrypoint`,
  and relative `--config`), `--config`, `--state-dir`, `--label`, `--entrypoint`, `--pause-marker`,
  `--no-conflict-check`.
- **Output:** supervisor events to the rotated `tick.log`. Under `launchd`, stdout and stderr go
  to `supervisor.log`, which `launchd` appends to without rotation. No `--json`.
- **Exit codes:** `0` clean stop, `1` startup/config/policy error, busy supervisor lock, or launchd
  conflict.

### `clock status`

Inspect the running clock supervisor state and lane status.

- **Who runs it:** you, or a view (read-only).
- **Call:** `slimemold clock status [--state-dir DIR] [--json]`
- **Options:** `--state-dir`, `--json` (always on).
- **Output:** JSON top-level fields: `schema_version`, `running`, `pid`, `started_at`,
  `updated_at`, `active`, `held_lanes`, `jobs`, `startup_error`, `config_error`, `conflict_error`.
- **Exit codes:** `0` ok, `1` error probing lock or state.

## `cycle`

Inspect, shut down, or restart the whole fleet's bound sessions.

- **Guide:** [Pausing and stopping](pausing-and-stopping.md).

### `cycle shutdown`

Ask every bound session on the recipient list to save and exit, and wait for them to stop.

- **Who runs it:** you, at a terminal, outside any bound agent session, while starts are paused.
- **Call:** `slimemold cycle shutdown [--wait SECONDS] [--force | --force-unseen]`
- **Options:** `--wait` (default `600`, `>= 0`), `--force` (end remaining sessions after waiting),
  `--force-unseen` (like `--force`, also for sessions that cannot receive the notice).
- **Output:** streaming progress and verdict lines on stdout; errors on stderr. No `--json`.
- **Exit codes:** `0` all sessions ended, `1` runtime/store error, `2` refused (caller/pause gate,
  missing `clock_recipients`, wait too short for `--force`, busy lock), `3` unfinished,
  `130` interrupted.

### `cycle start`

Start the agents recorded by the previous shutdown.

- **Who runs it:** you, at a terminal, outside any bound agent session, while starts are allowed.
- **Call:** `slimemold cycle start [--wait SECONDS]`
- **Options:** `--wait` (default `300`, `>= 0`).
- **Output:** streaming progress and verdict lines on stdout; errors on stderr. No `--json`.
- **Exit codes:** `0` all recorded agents running, `1` runtime/store error, `2` refused (gate or busy
  lock), `3` unfinished, `130` interrupted.

### `cycle status`

Show pause state, bound/ended/unmanaged sessions, leftovers and unsaved worktrees.

- **Who runs it:** you, or a view (read-only).
- **Call:** `slimemold cycle status [--config FILE] [--json] [--repo PATH]... [--split-repo GIT_DIR WORK_TREE]...`
- **Options:** `--config`, `--json`, `--repo` (repeatable), `--split-repo` (repeatable pair).
- **Output:** `--json` top-level fields: `schema_version`, `paused`, `sessions`, `ended_sessions`,
  `unmanaged_sessions`, `leftovers`, `worktrees`, `problems`, `unchecked`, `open`. Text prints a
  readable report; problems go to stderr.
- **Exit codes:** `0` ok, `1` config/store error, `2` refused, `130` interrupted.
- **JSON schema:** [JSON output](json-output.md#cycle).

## `digest`

Print the next daily digest without sending or storing anything.

- **Who runs it:** you, or an agent (read-only).
- **Call:** `slimemold digest [--tasks] [--as-clock] [--config FILE] [--state-dir DIR]`
- **Options:** `--tasks` (prints only the finished tasks that no delivered digest has reported and
  that nobody asked for), `--as-clock` (reads the clock's config, policy and state; cannot be combined with
  `--config` or `--state-dir`), `--config` (default `$XDG_CONFIG_HOME/slimemold/digest.toml`, or
  `~/.config/slimemold/digest.toml`; reads sibling `poll.toml`, `usage.toml`, and
  `digest-tasks.toml` beside it; interactive only), `--state-dir` (interactive only).
- **Output:** prints the digest text to stdout (the saved undelivered message if one is pending,
  otherwise a fresh preview without updating `digest.json` or `digest-tasks.json`). `old-key-ignored`
  and `kinds-ignored` warnings go to stderr as JSONL. No `--json`.
  With `--tasks`: one line for each task, its key, a tab and its title on one line without control
  characters; nothing when there is no such task. It reads only `digest.toml`, `digest-tasks.toml`
  and the task memory, and runs `finished_command`. While an undelivered digest is saved, its tasks
  are still listed, together with those finished since.
- **Exit codes:** `0` printed (with `--tasks`, also when there is nothing to list), `1` invalid flag
  combination, missing/unreadable `digest.toml`, or state error; with `--tasks`, also when the task
  list is not configured or cannot be read.
- **Guide:** [Alerts and the daily digest](alerts-and-the-daily-digest.md#3-get-one-summary-a-day).

## `dispatch`

Record a task dispatch request for a spore and return a receipt.

- **Who runs it:** a live bound fleet agent session (becomes the request's `lead`).
- **Call:** `slimemold dispatch --project NAME --task KEY (--level NAME | --profile NAME) [--priority {normal,high}] --brief FILE [--state-dir DIR]`
- **Options:** `--project` (required), `--task` (required), `--level` (from `spores/levels.toml`),
  `--profile` (from `spores/profiles.toml` when `levels.toml` is absent), `--priority` (default
  `normal`; `high` requires `--level`), `--brief` (required path), `--state-dir`.
- **Output:** always prints one JSON object (no `--json` flag): `project`, `task`, `lead`,
  `status` (`"waiting"`), `receipt` (plus `profile`, `level`, `subscription`, `priority`, `reason`
  when `--level` is used).
- **Exit codes:** `0` recorded or identical replay, `1` refused/validation/store error, `3` deferred
  (all subscriptions slow/stop or full/out).
- **Guide:** [Spores and levels](spores-and-levels.md#1-hand-out-a-task-and-follow-it-to-the-end).

## `exit`

Request a graceful shutdown of the calling bound session.

- **Who runs it:** an agent in its own live bound session (refused in side sessions and on Codex,
  which uses the `slimemold.exit` MCP tool).
- **Call:** `slimemold exit`
- **Options:** `-h`/`--help` only.
- **Output:** `slimemold exit: requested <receipt>` on stdout, or `slimemold exit: refused: <why>`
  on stderr. No `--json`.
- **Exit codes:** `0` requested, `1` refused or error.
- **Guide:** [Agent programs](agent-programs.md).

## `fork`

Start a forked agent pane from a prepared capture receipt.

- **Guide:** [Day-to-day operation](day-to-day-operation.md#4-talk-to-a-copy-while-the-original-works-on).

### `fork start`

Start a forked session from a version-1 JSON receipt read on stdin (max 1 MiB).

- **Who runs it:** Slime Mold (or another tool holding a capture receipt). Enforces the start/pause
  policy check.
- **Call:** `slimemold fork start --original ID --effort VALUE [--notice-file FILE] [--socket PATH] [--config FILE]`
- **Options:** `--original` (required), `--effort` (required), `--notice-file`, `--socket`
  (required outside tmux), `--config`.
- **Output:** always prints one JSON object (no `--json` flag): `version`, `status` (`"started"`,
  `"already_running"`, or `"refused"`), plus `operation_id`, `session_id`, `tmux_socket`,
  `tmux_session`, `tmux_pane` on success or `error` on refusal. Start records live in
  `~/.local/state/slimemold/clock/fork-starts/` regardless of `XDG_STATE_HOME` or `HOME`.
- **JSON schema:** [JSON output](json-output.md#fork-start).
- **Exit codes:** `0` started/already running, `1` refused/error, `2` invalid options, `69` policy
  unavailable, `75` starts paused.

## `health`

Report whether each clock job ran and succeeded within its expected interval.

- **Who runs it:** you, or a view (read-only).
- **Call:** `slimemold health [--json] [--state-dir DIR] [--launchd-label LABEL]`
- **Options:** `--json` (always on), `--state-dir`, `--launchd-label`.
- **Output:** always prints JSON: `schema_version`, `version`, `commit`, `generated_at`, `status`
  (`"ok"` or `"error"`), `warnings`, plus `latest_pause`, `jobs`, `restart_misses` (and
  `supervisor`, `leftover_sessions` when applicable), or `error` when unreadable.
- **Exit codes:** `0` all jobs healthy, `1` any job unhealthy, `2` history store unreadable.
- **Guide:** [Health, history and the watchdog](health-history-and-the-watchdog.md#check-the-clock-jobs-with-health).

## `init`

Guide setup or safe undo of the first small fleet from packaged `first-fleet` resources.

- **Who runs it:** you.
- **Call:** `slimemold init [--preset empty|minimal|larger] [--dir DIR] [--prepared] [--no-launch] [--undo]`
- **Options:** `--preset` (prompts interactively when omitted; currently only `minimal` is available;
  `empty` and `larger` report not yet available and change nothing), `--dir` (default
  `~/first-fleet`), `--prepared` (confirm that the
  manual Claude settings, Hooklinesinker hooks, and first-start steps are done so `init` may
  launch `gardener`), `--no-launch` (stop after `sync`), `--undo` (remove only unmodified
  init-managed files, owned sync outputs, and empty directories, preserving edits, unrelated files,
  credentials, and shared settings).
- **Output:** progress messages and next-step instructions on stdout/stderr. No `--json`.
- **Exit codes:** `0` setup or undo completed, `1` unavailable preset, missing prerequisite,
  file collision, pending manual step (policy or Claude first start), active sessions on undo, or
  tool failure.
- **Guide:** [Getting started](getting-started.md#guided-setup-with-slimemold-init).

## `integration`

### `integration export`

- **Who runs it:** you, or a configuration tool.
- **Call:** `slimemold integration export antigravity`
- **Output:** one JSON object on stdout with the `zz-callboard-autojoin` and `slimemold-exit` hook
  groups for this runtime. Merge the groups into the profile through your configuration tool.
- **Exit codes:** `0` success, `2` invalid arguments.
- **Guide:** [Antigravity](agent-programs.md#antigravity).

## `job`

List, inspect, run, or finish scheduled and command-triggered autonomous jobs.

- **Guide:** [Jobs, triggers and watches](jobs-triggers-and-watches.md).

### `job finish`

Record the calling job session's result file and close its attempt.

- **Who runs it:** the job session only (must be ready, bound and linked to an active job run).
- **Call:** `slimemold job finish --result FILE [--failed] [--state-dir DIR] [--json]`
- **Options:** `--result` (required), `--failed`, `--state-dir`, `--json`.
- **Output:** `--json` top-level fields: `schema_version`, `status` (`"ok"` or `"error"`),
  `receipt`, `run_id`, `job`, `outcome` (`error` on failure). Text prints a one-line summary.
- **Exit codes:** `0` filed, `1` refused or error.

### `job list`

List configured jobs, their schedules, active runs and latest run.

- **Who runs it:** you, or an agent (read-only).
- **Call:** `slimemold job list [--config FILE] [--state-dir DIR] [--json]`
- **Options:** `--config`, `--state-dir`, `--json`.
- **Output:** `--json` top-level fields: `schema_version`, `jobs` (errors: `schema_version`,
  `status`, `error`). Text prints a table or `No jobs configured.`
- **Exit codes:** `0` ok, `1` error.

### `job run`

Run a configured job now, or resume watching an existing run.

- **Who runs it:** you, or the clock service (`--as-clock`, and `--resume` for orphaned watchers).
- **Call:** `slimemold job run NAME [--config FILE] [--state-dir DIR] [--json] [--resume RUN_ID] [--as-clock]`
- **Options:** `--config` (interactive only), `--state-dir` (interactive only), `--json`,
  `--resume` (skips the `--as-clock` pause check on new runs), `--as-clock` (forbids `--config` and
  `--state-dir`).
- **Output:** `--json` top-level fields on a run: `schema_version`, `run_id`, `job`, `source`,
  `slot_minute`, `state`, `status`, `finish_outcome`, `end_kind`, `reason`, `limit_minutes`,
  `created_at`, `started_at`, `ended_at`, `result_path`, `input_path`, `input_ids`, `item`,
  `project`. Busy/paused/unavailable/deferred return `schema_version`, `job`, `status`, `reason`;
  errors return `schema_version`, `status`, `error`, `job`, `reason`.
- **Exit codes:** `0` succeeded (or `already_watched` on `--resume`), `1` failed/forced/error,
  `2` skipped/busy/paused/unavailable, `3` deferred by pacing, `130` interrupted.

### `job show`

Show one job definition and its recent runs, or one run by its 32-hex run ID.

- **Who runs it:** you, or an agent (read-only).
- **Call:** `slimemold job show TARGET [--limit N] [--config FILE] [--state-dir DIR] [--json]`
- **Options:** `--limit` (default `20`, `>= 1`), `--config`, `--state-dir`, `--json`.
- **Output:** `--json` top-level fields: `schema_version`, `kind` (`"run"` or `"job"`), plus run
  fields (`run_id`, `job`, `source`, `slot_minute`, `state`, `finish_outcome`, `end_kind`, `reason`,
  `limit_minutes`, `created_at`, `started_at`, `ended_at`, `attempts`, `input_path`, `input_ids`,
  `item`, `project`, `result_path`, `result`) or job fields (`name`, `status`, `level`, `project`,
  `priority`, `limit_minutes`, `cron`, `trigger`, `next_slot`, `active_run`, `active_runs`, `runs`;
  `error`/`unconfigured` omit definition fields).
- **Exit codes:** `0` ok, `1` unknown target, invalid `--limit`, or error.

## `launch`

Replace this process with an agent program, started according to `launcher.toml`.

- **Who runs it:** Bellhop (via entries written by `sync`), Slime Mold's fork/side/spore launchers,
  or you. Re-execs isolated (`python -I -m slimemold.launch`) and checks the start/pause policy.
- **Call:** `slimemold launch [--config FILE] {claude,codex,pi,antigravity,opencode} MODEL EFFORT PROMPT_FILE [harness arguments]`
- **Options:** `--config FILE` (absolute path to `launcher.toml`), plus `-h`/`--help` (only
  intercepted when it is the first argument after `launch`). Internal stage markers (passed only by
  Slime Mold and its injector): `--fleet-core-prepare`, `--fleet-core-injected`.
- **Output:** replaces this process with the agent program. Holds write a JSON line to `hold_log`
  and print to stderr. No `--json`.
- **Exit codes:** replaced on success, `1` error, `69` policy unavailable, `75` starts paused.
- **Guide:** [Secrets](secrets.md) (contributor and wrapper details: [Launcher internals](../launcher.md)).

## `log`

Print recent events from the clock's run history (`history.sqlite3`).

- **Who runs it:** you, or a view (read-only).
- **Call:** `slimemold log [--json] [--state-dir DIR] [--limit N] [--since TS] [--before CURSOR]`
- **Options:** `--json` (always on), `--state-dir`, `--limit` (default `50`, `1`–`200`), `--since`
  (Unix seconds), `--before` (`event:<seq>` cursor).
- **Output:** always prints JSON: `schema_version`, `status` (`"ok"` or `"error"`), `entries`,
  `warnings`, `next_before` (or `error` on failure).
- **Exit codes:** `0` ok, `2` invalid argument or unreadable store.
- **Guide:** [Health, history and the watchdog](health-history-and-the-watchdog.md#2-what-happened).

## `models`

Show configured spore profiles joined with benchmark scores, or refresh those scores.

- **Who runs it:** you, or an agent (read-only).
- **Call:** `slimemold models [--json] [--config FILE] [--state-dir DIR]`
- **Options:** `--json`, `--config`, `--state-dir`.
- **Output:** `--json` top-level fields: `schema_version`, `generated_at`, `status` (`"off"`,
  `"unread"`, `"ok"`), `problem`, `source`, `fetched_at`, `index_version`, `profiles`. Text prints
  status, table, source and cost note.
- **Exit codes:** `0` ok (including `"off"` and `"unread"`), `1` config/profile load error.
- **Guide:** [Spores and levels](spores-and-levels.md#4-compare-models-with-benchmark-figures).
- **JSON schema:** [JSON output](json-output.md#models---json).

### `models refresh`

Fetch latest benchmark scores from Artificial Analysis using `ARTIFICIAL_ANALYSIS_KEY`.

- **Who runs it:** you, or the clock (`--scheduled`).
- **Call:** `slimemold models refresh [--state-dir DIR] [--scheduled]`
- **Options:** `--state-dir`, `--scheduled` (treats busy lock and fetch errors as exit `0`). Rejects
  parent `--json` and `--config`.
- **Output:** status line on stdout; errors (with key redacted) on stderr. No `--json`.
- **Exit codes:** `0` ok, key unset, or non-fatal `--scheduled` busy/fetch failure; `1` error;
  `2` invalid options (including parent `--json` or `--config`).

## `nudge`

Preview or run one quiet-team nudge check (and, under `--as-clock --apply`, housekeeping side jobs).

- **Who runs it:** you (preview/interactive), or the clock service (`--as-clock --apply`).
- **Call:** `slimemold nudge [--config FILE] [--as-clock] [--state-dir DIR] [--apply]`
- **Options:** `--config` (interactive only), `--as-clock` (forbids `--config` and `--state-dir`;
  checks `/etc/slimemold/clock.toml` and pause marker), `--state-dir` (interactive only), `--apply`
  (send the nudge and, with `--as-clock`, run direct-message recovery, alert delivery, digest,
  resource wakes, close nudges, record pruning and alert copies).
- **Output:** always JSONL: `event` (`"nudge"`), `status` (`"disabled"`, `"busy-lock"`, `"paused"`,
  `"restart-window"`, `"busy"`, `"waiting"`, `"attached"`, `"provider-out"`, `"sent"`), `at`, and
  status-specific fields (`target`, `apply`, `message`, `reason`, `decision`, `attached_unknown`,
  `waiting_for_provider`). Preview writes to stdout; `--apply` records to the run history store.
- **Exit codes:** `0` ok, disabled, paused under `--as-clock`, or busy lock; `1` error.
- **Guide:** [Schedules and the clock](schedules-and-the-clock.md#nudge-a-quiet-team).

## `pace`

Inspect subscription room, pin a subscription's level, or preview nightly agent moves.

- **Who runs it:** you, or an agent (read-only).
- **Call:** `slimemold pace [--json] [--config FILE] [--state-dir DIR]`
- **Options:** `--json`, `--config` (default `pace.toml`), `--state-dir`.
- **Output:** `--json` top-level fields: `schema_version`, `generated_at`, `subscriptions` (`null`
  when `pace.toml` is missing). Text prints one line per subscription.
- **Exit codes:** `0` ok (including missing `pace.toml`), `1` error.
- **Guide:** [Usage and limits](usage-and-limits.md#2-how-much-of-my-subscription-is-left-and-may-i-start-more).

### `pace move`

Preview the nightly agent move plan.

- **Who runs it:** you, or an agent (read-only).
- **Call:** `slimemold pace move [--json] [--config FILE] [--state-dir DIR]`
- **Options:** `--json`, `--config`, `--state-dir`.
- **Output:** `--json` top-level fields: `enabled` (`false`, or `true` with `night`, `decided`,
  `room_after_next_day`, `out`, `changes`). Text prints room figures and proposed changes.
- **Exit codes:** `0` ok (including disabled), `1` error.

### `pace pin`

Hold a subscription at `ok`, `slow`, or `stop` until a local timestamp.

- **Who runs it:** you.
- **Call:** `slimemold pace pin SUBSCRIPTION {ok,slow,stop} --until 'YYYY-MM-DD HH:MM' [--config FILE] [--state-dir DIR]`
- **Options:** `--until` (required, local time in `pace.toml`'s `zone`), `--config`, `--state-dir`.
  (Parent `--json` is refused with exit `2`.)
- **Output:** one-line status for the pinned subscription.
- **Exit codes:** `0` ok, `1` missing `pace.toml`, unknown subscription, bad `--until`, or error;
  `2` invalid arguments.

### `pace unpin`

Clear a manual pin on a subscription.

- **Who runs it:** you.
- **Call:** `slimemold pace unpin SUBSCRIPTION [--config FILE] [--state-dir DIR]`
- **Options:** `--config`, `--state-dir`. (Parent `--json` is refused with exit `2`.)
- **Output:** one-line status for the subscription.
- **Exit codes:** `0` ok, `1` error, `2` invalid arguments.

## `policy`

Inspect the installed administrator clock policy.

### `policy start-check`

Check whether `/etc/slimemold/clock.toml` and its pause marker allow new agent starts.

- **Who runs it:** you, or a program (read-only).
- **Call:** `slimemold policy start-check [--json]`
- **Options:** `--json` (always on).
- **Output:** always prints one JSON object: `schema_version`, `decision` (`"allowed"`, `"paused"`,
  `"unavailable"`), `reason`.
- **Exit codes:** `0` allowed, `69` unavailable, `75` paused.
- **Guide:** [Pausing and stopping](pausing-and-stopping.md#2-check-whether-it-is-paused).

## `poll`

Preview or run one GitHub poll round (plus configured task, update, idle/silent spore, waiting and
GitHub watch rounds).

- **Who runs it:** you (preview/interactive), or the clock service (`--as-clock --apply`).
- **Call:** `slimemold poll [--as-clock] [--apply] [--config FILE] [--state-dir DIR]`
- **Options:** `--as-clock` (forbids `--config` and `--state-dir`; checks policy and pause marker;
  on `--apply` also triggers due `cleanup`), `--apply` (save state and send notices), `--config`,
  `--state-dir`.
- **Output:** always JSONL (`event`, `status`, and round-specific finding fields). Preview writes to
  stdout; `--apply` records to the run history store.
- **Exit codes:** `0` ok, disabled, paused under `--as-clock`, or busy lock; `1` any failed
  sub-round or config/load error.
- **Guide:** [GitHub poll](github-poll.md).

## `pr`

Claim a pull request for work, or park/unpark an open pull request from stale-PR notices.

- **Guide:** [GitHub poll](github-poll.md#commands-and-options).

### `pr claim`

Claim a pull request URL for the calling agent or spore.

- **Who runs it:** a live bound agent session (repos without `lead`), or a spore
  (repos with `lead`).
- **Call:** `slimemold pr claim URL [--config FILE] [--state-dir DIR]`
- **Options:** `--config`, `--state-dir` (for repositories without a `lead`; refused with exit `2`
  when the repository has a `lead`, where spore claims use the installed clock config and state).
- **Output:** always JSON (no `--json` flag). Leadless repo: `event` (`"claim"`), `status`, `repo`,
  `number`, `agent`, `at`. Lead-owned repo: `attempt`, `repo`, `number`, `status`.
- **Exit codes:** `0` claimed or already claimed, `1` refused/error, `2` missing URL or
  `--config`/`--state-dir` on a lead-owned repository.

### `pr park`

Temporarily suppress stale-PR notices for an open pull request.

- **Who runs it:** the PR's `lead` or claimant (never a spore).
- **Call:** `slimemold pr park URL --reason TEXT`
- **Options:** `--reason` (required, one line, cut at 200 chars). Uses default XDG config/state
  paths; requires `stale-pulls.toml`.
- **Output:** always JSONL: `event` (`"park"`), `status` (`"parked"` or `"already-parked"`), `repo`,
  `number`, `agent`, `parked`, `at`.
- **Exit codes:** `0` ok, `1` refused/error, `2` missing arguments.

### `pr unpark`

Remove a park from a pull request.

- **Who runs it:** the PR's `lead` or claimant (never a spore).
- **Call:** `slimemold pr unpark URL`
- **Options:** `-h`/`--help` only. Uses default XDG config/state paths; requires `stale-pulls.toml`.
- **Output:** always JSONL: `event` (`"unpark"`), `status` (`"unparked"` or `"not-parked"`), `repo`,
  `number`, `agent`, `parked`, `at`.
- **Exit codes:** `0` ok, `1` refused/error, `2` missing URL.

## `provider`

Inspect provider outages and mark a provider out or back.

- **Guide:** [Usage and limits](usage-and-limits.md#3-what-happens-when-a-subscription-is-used-up).

### `provider back`

End a provider outage and optionally restart affected agents back on their own provider.

- **Who runs it:** you, or an agent (the calling session is spared). Always uses the real account
  home and clock paths.
- **Call:** `slimemold provider back PROVIDER [--yes] [--force] [--no-session] [--json]`
- **Options:** `--yes` (apply; default previews), `--force` (end stubborn sessions), `--no-session`
  (allow `--force` outside a session; requires `--force`), `--json` (progress goes to stderr).
- **Output:** `--json` preview fields: `schema_version`, `apply`, `refused`, `provider`, `until`,
  `already_out_until`, `changes`, `starts`, `could_end`, `left_alone`, `profiles`. Apply fields:
  `schema_version`, `apply`, `provider`, `until`, `moved`, `waiting`, `agents`, `profiles`,
  `finished`.
- **Exit codes:** `0` done (or preview ok, even when `refused` is set), `1` error, `2` refused/busy
  or config moved since `sync`, `3` apply finished with agents still open, `130` interrupted.

### `provider out`

Mark a provider out until a local timestamp and optionally move/restart affected agents.

- **Who runs it:** you, or an agent (the calling session is spared). Always uses the real account
  home and clock paths.
- **Call:** `slimemold provider out PROVIDER --until 'YYYY-MM-DD HH:MM' [--yes] [--force] [--no-session] [--json]`
- **Options:** `--until` (required local timestamp), `--yes`, `--force`, `--no-session`, `--json`.
- **Output:** same `--json` preview and apply fields as `provider back`.
- **Exit codes:** same as `provider back` (`0`, `1`, `2`, `3`, `130`).

### `provider status`

Show active provider outages, affected agents, nightly move state and profile usability.

- **Who runs it:** you, or an agent (read-only).
- **Call:** `slimemold provider status [--config FILE] [--json]`
- **Options:** `--config`, `--json`.
- **Output:** `--json` top-level fields: `schema_version`, `out`, `not_started_yet`,
  `affected_agents`, `profiles`, plus optional `nightly`.
- **Exit codes:** `0` ok, `1` error, `2` refused/busy.

## `pulls`

Print the GitHub poll's stored pull request list (`pulls.json`).

- **Who runs it:** you, or a view (read-only).
- **Call:** `slimemold pulls [--json] [--as-clock] [--config FILE] [--state-dir DIR]`
- **Options:** `--json` (always on), `--as-clock` (forbids `--config` and `--state-dir`),
  `--config`, `--state-dir`.
- **Output:** always prints JSON: `schema_version`, `generated_at`, `maintainer`, `warnings`,
  `repos`.
- **Exit codes:** `0` ok, `1` missing/unreadable config or `pulls.json`, or invalid flags.
- **Guide:** [GitHub poll](github-poll.md#pull-request-list).
- **JSON schema:** [JSON output](json-output.md#pulls---json).

## `resources`

Measure disk and machine resources, record samples, inspect findings, and handle exclusive workloads.

- **Guide:** [Housekeeping](housekeeping.md#3-is-there-room-for-a-build-and-what-uses-the-memory).

### `resources adopt`

Claim ownership of a resource finding from the calling bound session.

- **Who runs it:** a live bound session only (verified against the finding's launch record).
- **Call:** `slimemold resources adopt FINDING [--json]`
- **Options:** `--json` (compact JSON; always outputs JSON).
- **Output:** always JSON. On success, returns the case summary (`id`, `boot`, `pid`, `started_us`,
  `owner`, `sampled_at`, `cpu_seconds`, `cpu_min`, `cpu_max`, `last_cpu`, `status`, `reason`,
  `next_check_at`, `disposition`, `evidence`, `end_evidence`, `recorded_run`, `absent_at`,
  `owned_lifetime`, `adoption`, `audit` and optional timing/UID fields), or on unavailable/busy/full
  states `id`, `status`, `reason` (plus optional `next_check_at`, `adoption`). On `case_busy`, retry
  at the returned time.
- **Exit codes:** `0` ok, `1` refused/error, `2` missing argument.

### `resources defer`

Postpone follow-up on a resource finding until a future Unix timestamp.

- **Who runs it:** the `monitor` agent's bound session only (while starts are allowed).
- **Call:** `slimemold resources defer FINDING --until TS [--json]`
- **Options:** `--until` (required future Unix seconds), `--json` (compact JSON).
- **Output:** always JSON: `finding`, `due_at`. On `case_busy`, retry at the returned time.
- **Exit codes:** `0` ok, `1` refused/error, `2` missing arguments.

### `resources disk`

Read disk space now and optionally evaluate build start/running gates from `resources.toml`.

- **Who runs it:** you, or a build script (read-only).
- **Call:** `slimemold resources disk [--check-start | --check-running] [--running N] [--slot N] [--config FILE] [--json]`
- **Options:** `--check-start` (pair with optional `--running N`, `>= 0`), `--check-running` (pair
  with optional `--slot N`, `>= 1`), `--config`, `--json`.
- **Output:** `--json` top-level fields: `schema_version`, `path`, `at`, `total_bytes`,
  `free_bytes`, `available_bytes`, `available_source`, `available_known`, `valid`, `severity`,
  `reason`, `max_builds_to_start`, `max_builds_to_keep_running`, `thresholds`. Text prints figures,
  status, build limits and gate answer.
- **Exit codes:** `0` ok / gate passed, `75` gate refused (`wait` on `--check-start`, `stop` on
  `--check-running`), `1` read/config error or missing `build_tiers`, `2` invalid option combination.

### `resources follow`

Record a monitor disposition (and optional evidence reference) for a resource finding.

- **Who runs it:** the `monitor` agent's bound session only (while starts are allowed).
- **Call:** `slimemold resources follow FINDING [--disposition {exclusive,adopted,excluded,unresolved}] [--evidence REF] [--json]`
- **Options:** `--disposition` and `--evidence` (given together; `exclusive` also needs
  `/etc/slimemold/resource-cleanup.toml`), `--json` (compact JSON).
- **Output:** always JSON. Returns the same case summary fields as `resources adopt`, or on
  unavailable/unresolved/busy states `id`, `status`, `reason` (plus optional `next_check_at`).
- **Exit codes:** `0` ok, `1` refused/error, `2` invalid arguments.

### `resources history`

Read recent samples from `resources/readings.sqlite3`.

- **Who runs it:** you, or a view (read-only).
- **Call:** `slimemold resources history [--limit N] [--since TS] [--pid PID] [--state-dir DIR] [--json]`
- **Options:** `--limit` (default `60`, `1`–`360`), `--since`, `--pid`, `--state-dir`, `--json`
  (compact JSON).
- **Output:** always JSON: `schema_version`, `readings`.
- **Exit codes:** `0` ok, `1` out-of-range option or DB/OS error.

### `resources inspect`

Read live file-descriptor and socket counts for a verified process identity.

- **Who runs it:** you, or a supervisor.
- **Call:** `slimemold resources inspect --boot BOOT --pid PID --started-us US [--json]`
- **Options:** `--boot` (required), `--pid` (required), `--started-us` (required), `--json`
  (compact JSON).
- **Output:** always JSON: `open_fds`, `sockets`, `limit`.
- **Exit codes:** `0` ok, `1` stale/OS/value error, `2` missing required options.

### `resources register-exclusive`

Register a direct child process inside a dispatched Codex run as an exclusive workload.

- **Who runs it:** the supervisor process inside an unnamed dispatched Codex launch only.
- **Call:** `slimemold resources register-exclusive --boot BOOT --pid PID --started-us US [--json]`
- **Options:** `--boot`, `--pid`, `--started-us` (all required), `--json` (compact JSON).
- **Output:** always JSON: `evidence` (`"run:<hex>"`).
- **Exit codes:** `0` ok, `1` refused/error, `2` missing required options.

### `resources sample`

Record one resource reading in `resources/readings.sqlite3` (20 s deadline).

- **Who runs it:** the clock service, or you.
- **Call:** `slimemold resources sample [--config FILE] [--state-dir DIR] [--json]`
- **Options:** `--config`, `--state-dir`, `--json`.
- **Output:** `--json` prints `status` (`"recorded"`, `"busy"`, or `"already-sampled"`). Non-JSON
  prints nothing on success.
- **Exit codes:** `0` ok (including `"busy"` and `"already-sampled"`), `1` error.

### `resources status`

Show the latest resource reading and active/recent findings, or one finding and its case.

- **Who runs it:** you, or a view (read-only).
- **Call:** `slimemold resources status [--finding ID] [--state-dir DIR] [--json]`
- **Options:** `--finding`, `--state-dir`, `--json` (compact JSON).
- **Output:** always JSON. Without `--finding`: `schema_version`, `latest`, `findings`,
  `active_finding_count`, `recent_findings`. With `--finding`: `finding`, `case`.
- **Exit codes:** `0` ok, `1` invalid/missing finding or DB/OS error.

## `restart`

Preview or carry out a restart of one agent or all agents on the recipient list.

- **Who runs it:** anyone may preview. `--apply` requires you at a terminal, outside any bound
  agent session, while starts are allowed. When `/etc/slimemold/restart.toml` lists `callers`, a
  listed agent may run `--apply` (also with `--force` or `--force-unseen`) for one other agent on
  the recipient list while starts are allowed, even without a terminal. Never `--all`, never itself.
  A missing file keeps the terminal-only rule; a malformed or unprotected file refuses listed and
  unlisted agents with the reason without blocking the clock or a person at a terminal.
- **Call:** `slimemold restart (NAME | --all) [--apply] [--force | --force-unseen] [--json]`
- **Options:** `NAME` or `--all` (required), `--apply` (perform restarts; default previews),
  `--force` / `--force-unseen` (require `--apply`), `--json` (progress goes to stderr).
- **Output:** `--json` top-level fields: `schema_version`, `apply`, `restart`, `held`, `all`,
  `groups`, `agents`, `finished`. Text prints plan or live progress and verdict.
- **Exit codes:** `0` ok (or preview ok, even when `held` is set), `1` error, `2` refused/busy or
  bad arguments, `3` apply finished with agents still open, `130` interrupted.
- **Guide:** [Day-to-day operation](day-to-day-operation.md#6-restart-one-agent).

## `self`

Install, switch, restore, roll back, or check Slime Mold versions under a fixed prefix.

Pass fixed options before the action and caller operands after `--`.

- **Fixed options:** `--prefix DIR`, or both `--versions-dir DIR` and `--bin-dir DIR` (required);
  `--python PATH`, `--build-requirements FILE`, `--complete-marker NAME` (default
  `.slimemold-install-complete`), `--repo OWNER/REPO`, `--github-url URL`, `--github-api-url URL`,
  `--git-url URL`, `--build-find-links DIR`, `--git PATH`.
- **Caller operand:** `--keep=VERSION` (repeatable, requires `=`) pins an installed version against
  pruning on `install`, `restore`, `activate`, `rollback` (refused on `status` with exit `2`).
- **Who runs it:** you, or a deploy wrapper.
- **Guide:** [Updating and rolling back](updating-and-rolling-back.md).

### `self activate`

Switch offline to an already-installed version.

- **Call:** `slimemold self <fixed options> activate -- [--keep=VERSION]... VERSION`
- **Output:** `slimemold now at <v> (was <prev>)` or `slimemold already at <v>`.
- **Exit codes:** `0` ok, `1` install error, `2` usage error, `130` interrupted.

### `self install`

Install a release or verified main commit and switch `current` to it.

- **Call:** `slimemold self <fixed options> install [--main] -- [--keep=VERSION]... [VERSION|REF]`
- **Options:** `--main` (treat operand as a Git ref on main; omitting operand uses `origin/main`).
- **Output:** `slimemold now at <v> (was <prev>)` or `slimemold already at <v>`.
- **Exit codes:** `0` ok, `1` install error, `2` usage error, `130` interrupted.

### `self restore`

Install a release or verified main commit without switching `current`.

- **Call:** `slimemold self <fixed options> restore [--main] -- [--keep=VERSION]... [VERSION|REF]`
- **Options:** `--main` (allows omitting operand to use `origin/main`).
- **Output:** `slimemold <v> restored (current stays <curr|nothing>)`.
- **Exit codes:** `0` ok, `1` install error, `2` usage error, `130` interrupted.

### `self rollback`

Switch offline back to the recorded `previous` version.

- **Call:** `slimemold self <fixed options> rollback [-- [--keep=VERSION]...]`
- **Output:** `slimemold now at <v> (was <prev>)` or `slimemold already at <v>`.
- **Exit codes:** `0` ok, `1` install error, `2` usage error, `130` interrupted.

### `self status`

Show active, rollback and installed versions.

- **Call:** `slimemold self <fixed options> status [--json]`
- **Options:** `--json`.
- **Output:** `--json` top-level fields: `schema_version`, `versions_dir`, `bin_dir`, `current`,
  `previous`, `bin_link`, `installed`. Text prints `slimemold: not deployed` or active/rollback
  versions.
- **Exit codes:** `0` ok, `1` install error, `2` usage error, `130` interrupted.

## `selfcheck`

Check that the binary starts, config parses, the history store is usable and expected jobs are
loaded. The command is read-only.

- **Who runs it:** you, or a view (read-only).
- **Call:** `slimemold selfcheck [--json] [--config FILE] [--state-dir DIR] [--launchd-label LABEL]`
- **Options:** `--json` (always on), `--config`, `--state-dir`, `--launchd-label`.
- **Output:** always prints JSON: `schema_version`, `version`, `commit`, `generated_at`, `checks`
  (`binary_starts`, `config_parses`, `store_opens`, `jobs_loaded`).
- **Optional setup:** the config and job checks can pass as `not set up` when there is no sign that
  the recipient list or the clock was required. A passing result can describe an install without
  a clock.
- **Exit codes:** `0` all checks pass, `1` any check fails.
- **Guide:** [Health, history and the watchdog](health-history-and-the-watchdog.md#check-the-install-with-selfcheck).

## `sessions`

List live agent sessions (or recorded sessions from launch records and dispatches).

- **Who runs it:** you, or a program (read-only).
- **Call:** `slimemold sessions [--config FILE] [--json] [--recorded]`
- **Options:** `--config` (rejected with `--recorded`), `--json`, `--recorded` (requires `--json`;
  forbids `--config`).
- **Output:** `--json` top-level fields: `schema_version`, `sessions`, `problems`. Text prints a
  table; problems go to stderr.
- **Exit codes:** `0` ok (even with `problems`), `1` load error or invalid state home, `2` bad
  `--recorded` combination.
- **Guide:** [Day-to-day operation](day-to-day-operation.md#1-see-who-runs-and-what-each-is-doing).
- **JSON schema:** [JSON output](json-output.md#sessions).

## `spore`

Start, verify, claim, finish, accept, drop, close, retire and list spores. All
subcommands always print one JSON object (only `list` exposes `--json`).

- **Guide:** [Spores and levels](spores-and-levels.md).
- **JSON schema:** [JSON output](json-output.md#spore-list---json).

### `spore accept`

Accept a finished spore's pull requests or diagnostic findings.

- **Who runs it:** the request's `lead` agent session.
- **Call:** `slimemold spore accept ATTEMPT (--merged PR_URL... | --diagnosed ID RESULT SOURCE...)`
- **Output:** JSON: `attempt`, `accepted_at`.
- **Exit codes:** `0` ok, `1` refused or error.

### `spore answer`

Answer a spore's startup challenge from inside the spore session.

If reading the process list times out, Slime Mold checks it once more while the startup
deadline still allows it. A timeout on that check leaves the answer unrecorded.

- **Who runs it:** the spore session.
- **Call:** `slimemold spore answer ATTEMPT CHALLENGE`
- **Output:** JSON: `state`, `detail`, `session`. [OpenCode spores](spores-and-levels.md#opencode-spores)
  receive a `brief` string only on `ready`. On `waiting`, they repeat the command when the keyed
  start notice arrives.
- **Exit codes:** `0` state is not `"failed"`, `1` failed or error.

### `spore claim`

Claim a pull request from a spore session, or advance an Antigravity claim exchange from its lead.

- **Who runs it:** the spore session (URL form), or its `lead` (`--attempt` form).
- **Call:** `slimemold spore claim (URL | --attempt ATTEMPT [--retry CHALLENGE])`
- **Options:** `--attempt`, `--retry` (requires `--attempt`).
- **Output:** spore JSON: `attempt`, `repo`, `number`, `status`. Lead JSON: `attempt`, `state`,
  `detail`, `pulls`, `challenge`.
- **Exit codes:** `0` ok (not `"failed"`), `1` failed or error, `2` `--retry` without `--attempt`.

### `spore close`

Request shutdown of an accepted/finished spore and verify exit (and checkout cleanup).

- **Who runs it:** the request's `lead` agent session.
- **Call:** `slimemold spore close FINISH_RECEIPT`
- **Output:** ordinary and OpenCode JSON: `receipt`, `state`, optional `checkout`. Antigravity
  JSON: `attempt`, `receipt`, `state`, `queued`, `submission`, `processes`, `detail`, optional
  `checkout`.
- **Exit codes:** `0` ok, `1` error or post-send failure.

### `spore drop`

Record a lead's decision to drop a task attempt.

- **Who runs it:** the request's `lead` agent session.
- **Call:** `slimemold spore drop ATTEMPT --reason TEXT`
- **Output:** JSON: `attempt`, `decision`.
- **Exit codes:** `0` ok, `1` error.

### `spore finish`

File a spore's completion report, or advance an Antigravity finish exchange from its lead.

- **Who runs it:** the spore session (report flags + `--summary`), or its `lead` (`--attempt`).
- **Call:** `slimemold spore finish (--dropped DECISION | --diagnosed ID RESULT... | --merged URL SHA... | --attempt ATTEMPT) [--retry CHALLENGE] [--summary TEXT]`
- **Options:** `--summary` (required for spore finish; forbidden with `--attempt`), `--retry`
  (only with `--attempt`).
- **Output:** spore JSON: `receipt`. Lead JSON: `attempt`, `state`, `detail`, `receipt`, `report`,
  `challenge`.
- **Exit codes:** `0` ok, `1` failed or error, `2` invalid flag combination.

### `spore list`

List recorded dispatches and attempts from `dispatch.sqlite3`.

- **Who runs it:** you, or a view (read-only).
- **Call:** `slimemold spore list [--json] [--state-dir DIR]`
- **Options:** `--json` (always on), `--state-dir`.
- **Output:** always JSON: `schema_version`, `dispatches`.
- **Exit codes:** `0` ok, `1` store error.

### `spore retire`

Retire an unfinished or dropped attempt and verify its spore exited.

- **Who runs it:** the request's `lead` agent session.
- **Call:** `slimemold spore retire ATTEMPT_ID`
- **Output:** ordinary and OpenCode JSON: `attempt`, `receipt`, `state`, `queued`, optional
  `checkout`. Antigravity JSON matches `spore close`.
- **Exit codes:** `0` ok, `1` exit unverified, post-send failure, or error.

### `spore start`

Start a spore from its receipt (and optionally wait for readiness).

- **Who runs it:** the request's `lead` agent session.
- **Call:** `slimemold spore start [--wait] RECEIPT`
- **Options:** `--wait` waits for startup. OpenCode uses the original five-minute deadline.
  For other spores, `--wait` can retry unreadable reports for up to 15 s past the deadline.
- **Output:** JSON: `attempt`, `state`, `detail`, `session`.
- **Exit codes:** `0` ready/waiting/paused, `1` failed/unavailable/error, `3` unreadable past
  `--wait` deadline, `130` interrupted.

## `standards`

Show repository standards compliance, run the check command, or record manual judgements.

- **Who runs it:** you, or a view (read-only).
- **Call:** `slimemold standards [--json] [--config FILE] [--state-dir DIR]`
- **Options:** `--json`, `--config`, `--state-dir`.
- **Output:** `--json` top-level fields: `schema_version`, `generated_at`, `stale_after_days`,
  `checked_at`, `standards`, `projects`, `problems`, `totals`. Text prints the matrix and problems.
- **Exit codes:** `0` always (config/store issues appear in `problems`).
- **Guide:** [Housekeeping](housekeeping.md#4-one-check-for-all-repositories).

### `standards check`

Run the command in `standards.toml` and merge automated results into `standards.json`.

- **Who runs it:** you, or a scheduled job.
- **Call:** `slimemold standards check [--config FILE] [--state-dir DIR]`
- **Options:** `--config`, `--state-dir`. (Parent `--json` is refused with exit `2`.)
- **Output:** one-line summary of checked projects, standards and problem count.
- **Exit codes:** `0` ok (even with partial `problems`), `1` config/runner/lock/store error,
  `2` invalid arguments.

### `standards record`

Record a manual judgement (`follows` or `differs`) for a judged standard.

- **Who runs it:** you, or a lead agent.
- **Call:** `slimemold standards record --project NAME --standard ID --status {follows,differs} [--detail TEXT] [--config FILE] [--state-dir DIR]`
- **Options:** `--project`, `--standard`, `--status` (all required), `--detail`, `--config`,
  `--state-dir`. (Parent `--json` is refused with exit `2`.)
- **Output:** confirmation line.
- **Exit codes:** `0` ok, `1` lock/store/validation error, `2` missing arguments.

## `start`

Start one configured permanent agent in a private tmux terminal after checking start policy,
serializing concurrent starts and announcing to Bellhop. For agents with `managed_start = true`
(and `wake_command` rendered in Bellhop's config), Bellhop, the clock, `attach`, `restart`, fleet
cycles, provider return, and resource wakes all start the agent through this command.

- **Who runs it:** Bellhop (with `--wake`), Slime Mold, or you.
- **Call:** `slimemold start AGENT [--config FILE] [--wake | --wait] [--cause TEXT] [--source {wake,clock,attach,restart,cycle,provider-return,manual}] [--for-slot KEY] [--cycle-id ID] [--json]`
- **Options:** `--config` (`config.toml`), `--wake` (speak Bellhop's v1 `wake_command` JSON protocol
  on stdin/stdout), `--wait` (wait until the session binds or fails; returns `started` with
  `session_id` once bound), `--cause` (audit cause text),
  `--source` (default `manual`), `--for-slot` (scheduled slot key), `--cycle-id` (fleet shutdown
  cycle ID), `--json`. Hidden options (passed only by Slime Mold to its detached finisher):
  `--finish`, `--pane-pid`, `--server-pid`.
- **Output:** `--wake` and `--json` print one JSON object: `schema_version`, `outcome` (`"started"`,
  `"already_running"`, `"deferred"`, or `"failed"`), optional `request_id` (echoed under `--wake`),
  plus `attempt_id` and `deadline` (`started`; `--wait` adds `session_id` once bound), `session_id`
  (`already_running`, only for a session that existed before the call), `retry_at`
  (`deferred` only, capped at 15 minutes; non-`--wake` adds `reason`, `message`, optional
  `attempt_id`), or `reason` and `message` (`failed`). Under `--wake`, unreadable or missing local
  config, launcher, definitions, provider record, or start record answer `deferred` so waiting
  messages are not dropped. Text prints a one-line status.
- **Exit codes:** with `--wake`, always `0` (outcome is in JSON). Without `--wake`: `0` `started`
  or `already_running`, `75` `deferred`, `1` `failed`, `2` usage error.
- **Guide:** [Managed start](agents.md#managed-start).

## `status`

Show recent trigger runs and the latest trigger recorded per agent.

- **Who runs it:** you, or a view (read-only).
- **Call:** `slimemold status [--json] [--state-dir DIR] [--limit N]`
- **Options:** `--json` (always on), `--state-dir`, `--limit` (default `50`, `1`–`200`).
- **Output:** always prints JSON: `schema_version`, `status` (`"ok"` or `"error"`), `agents`,
  `triggers`, `warnings` (or `error` on failure). Note: live session phase and session ID are not
  read from Bellhop here. Before history exists, the lists are empty and the warning is
  `no run history yet`.
- **Exit codes:** `0` ok, `2` invalid limit or unreadable store.
- **Guide:** [Health, history and the watchdog](health-history-and-the-watchdog.md#check-recent-triggers-with-status).

## `sync`

Render agent prompts, update the managed block in Bellhop's config, write `jobs.schedule`, and
optionally install reviewed rule files from `rules/`.

- **Who runs it:** you (or the sync account).
- **Call:** `slimemold sync [--config FILE] [--rules-commit OID] [--overwrite-rules]`
- **Options:** `--config` (default `config.toml`), `--rules-commit` (full commit object ID),
  `--overwrite-rules` (requires `--rules-commit`; replaces differing unmanaged or modified rule
  files).
- **Output:** summary lines on stdout; recipient/copy/skipped-rules warnings on stderr. No `--json`.
- **Exit codes:** `0` ok, `1` validation, collision, conflict, lock or I/O error.
- **Guide:** [Agents](agents.md) and [Configuration files](configuration-files.md#how-rules-and-slimemold-rules-work).

## `tick`

Preview due scheduled slots or run one scheduler tick (plus due jobs and watches).

- **Who runs it:** you (preview/interactive), or the clock service (`--as-clock --apply`).
- **Call:** `slimemold tick [--config FILE | --schedule FILE] [--as-clock] [--state-dir DIR] [--apply]`
- **Options:** `--config` / `--schedule` (mutually exclusive, interactive only), `--as-clock`
  (forbids `--config`, `--schedule` and `--state-dir`; checks policy and pause marker),
  `--state-dir` (interactive only), `--apply` (perform due launches, restarts, jobs and watch
  checks/deliveries).
- **Output:** always JSONL (`event`, `status`, `at`, slot/phase fields). Preview writes to stdout;
  `--apply` records to the run history store (pause events still print to stdout).
- **Exit codes:** `0` ok, paused under `--as-clock`, or non-overdue busy lock; `1` overdue lock,
  slot errors, outage-return failure, or config/policy/store error.
- **Guide:** [Schedules and the clock](schedules-and-the-clock.md).

## `trace`

Follow one trigger ID through its actions and linked Bellhop/Callboard message IDs.

- **Who runs it:** you, or a view (read-only).
- **Call:** `slimemold trace ID [--json] [--state-dir DIR]`
- **Options:** `--json` (always on), `--state-dir`.
- **Output:** always prints JSON: `schema_version`, `status` (`"ok"` or `"error"`), `warnings`,
  `trigger`, `actions`, `links` (or `error` on failure). Before history exists, the error is
  `trigger_not_found` with message `no run history yet`.
- **Exit codes:** `0` ok, `2` not found, invalid ID, or unreadable store.
- **Guide:** [Health, history and the watchdog](health-history-and-the-watchdog.md#2-what-happened).

## `usage`

Refresh or display the daily token-usage report (`usage-report.json`).

- **Guide:** [Usage and limits](usage-and-limits.md#1-what-has-each-agent-used).

### `usage refresh`

Run Ringleader to aggregate one closed day's token usage into `usage-report.json`.

- **Who runs it:** you, or the clock service (detached after the first applied poll at or after
  `at` or `recheck_at`).
- **Call:** `slimemold usage refresh [--as-clock] [--config FILE] [--state-dir DIR] [--day YYYY-MM-DD] [--json]`
- **Options:** `--as-clock` (forbids `--config` and `--state-dir`), `--config`, `--state-dir`,
  `--day`, `--json`. Hidden option: `--scheduled` (passed by the clock service for `recheck_at`
  slots; exits `0` with `done` when the slot is already complete or not due).
- **Output:** `--json` top-level fields: `event` (`"usage-refresh"`), `status` (`"ok"`, `"partial"`,
  `"paused"`, `"unconfigured"`, `"busy"`, `"done"`, `"error"`), plus optional `day`, `warnings`,
  `prior_report_archived`, `reason`, `message`.
- **Exit codes:** `0` ok, `partial`, `paused`, `unconfigured`, `busy`, or `done`; `1` error.

### `usage report`

Print the saved daily token-usage report.

- **Who runs it:** you, or a view (read-only).
- **Call:** `slimemold usage report [--json] [--as-clock] [--config FILE] [--state-dir DIR]`
- **Options:** `--json` (always on), `--as-clock` (forbids `--config` and `--state-dir`),
  `--config`, `--state-dir`.
- **Output:** always prints JSON: `schema_version`, `status` (`"ok"`, `"stale"`, `"missing"`,
  `"unconfigured"`, `"paused"`, `"unreadable"`), `generated_at`, `zone`, `days`, `warnings`,
  `rows`, `coverage`.
- **Exit codes:** `0` ok (for every report status), `1` invalid `--as-clock` flag combination.

## `waiting`

Rebuild, serve, snooze, unsnooze, or answer items waiting for the maintainer. All subcommands forbid
combining `--as-clock` with `--config` or `--state-dir` (exit `1`).

- **Guide:** [Tasks and open work](tasks-and-open-work.md#rebuilding-and-snoozing-the-waiting-list).

### `waiting answer`

Record the maintainer's `--confirm` or `--error` answer to a trial task (`needs: "confirm"`).

- **Who runs it:** you. Reads up to 4,096 UTF-8 bytes from stdin when non-TTY.
- **Call:** `slimemold waiting answer KEY (--confirm | --error) [--as-clock] [--config FILE] [--state-dir DIR]`
- **Options:** `--confirm` or `--error` (required), `--as-clock`, `--config`, `--state-dir`.
- **Output:** always JSONL: `event` (`"waiting-answer"`), `status` (`"answered"`, `"refused"`,
  `"error"`), `key`, plus `id`/`outcome`/`notification`, `reason`, or `error`.
- **Exit codes:** `0` answered, `1` refused or error, `2` invalid arguments or empty key.

### `waiting collect`

Rebuild `waiting.json` directly using the caller's GitHub token.

- **Who runs it:** you, or `waiting serve`'s wrapper.
- **Call:** `slimemold waiting collect [--as-clock] [--config FILE] [--state-dir DIR]`
- **Options:** `--as-clock`, `--config`, `--state-dir`.
- **Output:** always JSONL: `event` (`"waiting-collect"`), `status` (`"collected"`, `"busy"`,
  `"refused"`, `"error"`), plus `refreshed_at`/`complete`/`problems`, `reason`, or `error`.
- **Exit codes:** `0` collected or busy, `1` refused or error, `2` invalid arguments.

### `waiting refresh`

Queue a refresh request in `waiting-requests/` and wait up to 28 s for `waiting serve`.

- **Who runs it:** you, or a view (no GitHub token needed).
- **Call:** `slimemold waiting refresh [--as-clock] [--config FILE] [--state-dir DIR]`
- **Options:** `--as-clock`, `--config`, `--state-dir`.
- **Output:** always JSONL: `event` (`"waiting-refresh"`), `status` (`"refreshed"`, `"pending"`,
  `"refused"`, `"error"`), plus `refreshed_at`/`complete`/`problems`, `reason` (`"not-picked-up"`,
  `"still-running"` on `pending`; `"not-configured"` on `refused` when the poll is off), or `error`.
- **Exit codes:** `0` refreshed, `1` pending, refused or error, `2` invalid arguments.

### `waiting serve`

Watch `waiting-requests/` and run a collector command for each request.

- **Who runs it:** `slimemold clock run` (under `[jobs.waiting]`), or a service manager.
- **Call:** `slimemold waiting serve [--exit-with-parent] [--as-clock] [--config FILE] [--state-dir DIR] -- COMMAND [ARGS...]`
- **Options:** `--exit-with-parent`, `--as-clock`, `--config`, `--state-dir`.
- **Output:** JSONL events: `event` (`"waiting-serve"`), `duration_ms`, `status`, optional `exit`,
  `other_groups_left`, `ownership_lost`, `cleanup_incomplete`.
- **Exit codes:** `0` clean stop, `2` missing command or invalid arguments/paths.

### `waiting snooze`

Temporarily hide one waiting item until an RFC 3339 timestamp (max 7 days ahead).

- **Who runs it:** you, or a view.
- **Call:** `slimemold waiting snooze KEY --until TIMESTAMP [--as-clock] [--config FILE] [--state-dir DIR]`
- **Options:** `--until` (required RFC 3339), `--as-clock`, `--config`, `--state-dir`.
- **Output:** always JSONL: `event` (`"waiting-snooze"`), `status` (`"snoozed"`, `"refused"`,
  `"error"`), `key`, plus `until`/`snoozed_at`, `reason` (`"unknown-key"`, `"until-past"`,
  `"until-too-far"`, `"list-unavailable"`), or `error`.
- **Exit codes:** `0` snoozed, `1` refused or error, `2` invalid arguments or empty key.

### `waiting unsnooze`

Show a snoozed waiting item again before its snooze expires.

- **Who runs it:** you, or a view.
- **Call:** `slimemold waiting unsnooze KEY [--as-clock] [--config FILE] [--state-dir DIR]`
- **Options:** `--as-clock`, `--config`, `--state-dir`.
- **Output:** always JSONL: `event` (`"waiting-unsnooze"`), `status` (`"unsnoozed"`,
  `"not-snoozed"`, `"error"`), `key`, optional `error`.
- **Exit codes:** `0` unsnoozed or not snoozed, `1` error, `2` invalid arguments or empty key.

## `watch`

Register, list, inspect, or cancel one-shot watches. Every subcommand requires a verified bound
named agent session on the recipient list (refuses side sessions, spores, job sessions
and disabled `watches.toml`). Uses fixed default paths (no `--config`/`--state-dir`).

- **Guide:** [Jobs, triggers and watches](jobs-triggers-and-watches.md#4-once-an-event-has-happened).

### `watch add`

Register a watch of one of three built-in kinds.

- **Call:**
  - `slimemold watch add pr-merged --repo OWNER/NAME --pr N [--interval S] (--expires-in S | --expires-at TS) [--json]`
  - `slimemold watch add release-published --repo OWNER/NAME --tag TAG [--interval S] (--expires-in S | --expires-at TS) [--json]`
  - `slimemold watch add installed-version --source NAME --version VER [--interval S] (--expires-in S | --expires-at TS) [--json]`
- **Options:** `--repo`, `--pr`, `--tag`, `--source`, `--version` (per kind, required); `--interval`
  (seconds, bounded by `watches.toml`); `--expires-in` (seconds) or `--expires-at` (Unix seconds or
  timezone-aware ISO-8601); `--json`.
- **Output:** `--json` top-level fields: `schema_version`, `status` (`"ok"` or `"error"`), `watch`
  (or `error`). Text prints a one-line confirmation.
- **Exit codes:** `0` ok, `1` refused or error, `2` invalid arguments.

### `watch cancel`

Cancel an active watch owned by the calling agent.

- **Call:** `slimemold watch cancel WATCH_ID [--json]`
- **Output:** `--json` top-level fields: `schema_version`, `status` (`"cancelled"` or `"error"`),
  `watch` (or `error`).
- **Exit codes:** `0` ok, `1` refused or error.

### `watch list`

List watches owned by the calling agent.

- **Call:** `slimemold watch list [--all] [--json]`
- **Options:** `--all` (include settled and cancelled watches), `--json`.
- **Output:** `--json` top-level fields: `schema_version`, `status` (`"ok"` or `"error"`),
  `owner`, `watches` (or `error`). Text prints a table or `No watches found.`
- **Exit codes:** `0` ok, `1` refused or error.

### `watch show`

Show one watch owned by the calling agent.

- **Call:** `slimemold watch show WATCH_ID [--json]`
- **Output:** `--json` top-level fields: `schema_version`, `status` (`"ok"` or `"error"`), `watch`
  (or `error`). Text prints a key-value block.
- **Exit codes:** `0` ok, `1` refused or error.

## `work`

Print the read-only snapshot of open tasks, pull requests, spores, sessions, providers and items
waiting for the maintainer.

- **Who runs it:** you, or a view (read-only).
- **Call:** `slimemold work [--json] [--as-clock] [--config FILE] [--state-dir DIR]`
- **Options:** `--json` (always on), `--as-clock` (forbids `--config` and `--state-dir`),
  `--config`, `--state-dir`.
- **Output:** always prints JSON: `schema_version`, `generated_at`, `stale_after_days`, `warnings`,
  `sources`, `owners`, `unowned`, `projects`, `waiting_for_maintainer`, `providers`, `subscriptions`.
- **Exit codes:** `0` ok (even if individual sources are unreadable or unconfigured), `1` config
  or flag error.
- **Guide:** [Tasks and open work](tasks-and-open-work.md).
- **JSON schema:** [JSON output](json-output.md#work---json).
