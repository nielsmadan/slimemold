# Configuration files

> [!WARNING]
> Slime Mold is pre-alpha. Commands, files and formats change without notice.

This page lists every configuration file Slime Mold reads: where it goes, who may write to it,
whether it may be a symlink or come from `rules/`, what happens when it is missing or has an
unknown key, and its keys. Where a guide already holds a file's complete key table, this page lists
the key names and links to that table. For commands, see [Commands](commands.md).

## Index

| File | Folder | What it sets |
| --- | --- | --- |
| [`/etc/slimemold/clock.toml`](#etcslimemoldclocktoml) | `/etc/slimemold/` | Administrator recipient cap and pause marker path |
| [`/etc/slimemold/resource-cleanup.toml`](#etcslimemoldresource-cleanuptoml) | `/etc/slimemold/` | Administrator grant letting `monitor` stop exclusive workloads |
| [`/etc/slimemold/restart.toml`](#etcslimemoldrestarttoml) | `/etc/slimemold/` | Administrator grant letting listed agents run `slimemold restart NAME --apply` for one other agent |
| [`AGENTS.md`](#agentsmd) | definitions repo | Layered instructions compiled into each agent prompt |
| [`APPROVAL.md`](#approvalmd) | definitions repo | Optional approval rules placed after root `AGENTS.md` |
| [`agent.toml`](#agenttoml) | definitions repo | One agent's program, model, effort, folder and schedule |
| [`alert-copies.toml`](#alert-copiestoml) | `~/.config/slimemold/` or `rules/` | Agents that receive copies of room alerts |
| [`alerts.toml`](#alertstoml) | `~/.config/slimemold/` or `rules/` | Room name for fault alerts |
| [`attached-idle.toml`](#attached-idletoml) | `~/.config/slimemold/` or `rules/` | Idle hours and exclusions for closing side sessions and forks |
| [`cleanup.toml`](#cleanuptoml) | `~/.config/slimemold/` or `rules/` | Daily cleanup mode, schedule, roots and exact targets |
| [`clock-service.toml`](#clock-servicetoml) | `/etc/slimemold/` or `~/.config/slimemold/` | Clock service path, log dir, jobs, secrets and timed jobs |
| [`config.toml`](#configtoml) | `~/.config/slimemold/` | Core paths, launcher, homes, schedule file, recipients and nudge |
| [`digest-tasks.toml`](#digest-taskstoml) | `~/.config/slimemold/` | Hand-written digest task counts (ignored when `digest.toml` has `[tasks]`) |
| [`digest.toml`](#digesttoml) | `~/.config/slimemold/` or `rules/` | Daily digest room, time, formatting, text job and task counts |
| [`job.toml`](#jobtoml) | definitions repo (`jobs/<name>/`) | Scheduled or triggered autonomous job definition |
| [`jobs.schedule`](#jobsschedule) | set by `schedule_file` | Generated JSONL schedule written by `slimemold sync` |
| [`launcher.toml`](#launchertoml) | set by `launcher_file` | Agent-program homes, `PATH`, env, secrets injector and sandboxes |
| [`leftover-alerts.toml`](#leftover-alertstoml) | `~/.config/slimemold/` or `rules/` | Enables leftover-session alerts |
| [`leftover-coverage-alerts.toml`](#leftover-coverage-alertstoml) | `~/.config/slimemold/` or `rules/` | Enables incomplete leftover-scan alerts |
| [`pace.toml`](#pacetoml) | `~/.config/slimemold/` or `rules/` | Subscription pacing thresholds, notices and nightly moves |
| [`pause marker`](#pause-marker) | set by `pause_marker` | Root-owned file pausing starts or requesting shutdown |
| [`poll.toml`](#polltoml) | `~/.config/slimemold/` or `rules/` | GitHub poll logins, reviewers and watched repositories |
| [`ready-tasks.toml`](#ready-taskstoml) | `~/.config/slimemold/` or `rules/` | Ready-task wake command, owner field and pacing policy |
| [`recipients.toml`](#recipientstoml) | `~/.config/slimemold/` or `rules/` | Reviewed list of agents the clock may message |
| [`red-reminders.toml`](#red-reminderstoml) | `~/.config/slimemold/` or `rules/` | Interval in days for reminding about red branches/PRs |
| [`releases.toml`](#releasestoml) | `~/.config/slimemold/` or `rules/` | When a project's agent is told that a release is due |
| [`resources.toml`](#resourcestoml) | `~/.config/slimemold/` or `rules/` | Monitor agent and disk/build-tier thresholds |
| [`reviewed-merges.toml`](#reviewed-mergestoml) | `~/.config/slimemold/` or `rules/` | Label marking maintainer-reviewed merges |
| [`spores/levels.toml`](#sporeslevelstoml) | definitions repo | Spore capability levels mapped to subscription profiles |
| [`spores/profiles.toml`](#sporesprofilestoml) | definitions repo | Spore program, model, effort and training-policy profiles |
| [`spores/projects.toml`](#sporesprojectstoml) | definitions repo | Project privacy classes for spore and job model selection |
| [`stale-pulls.toml`](#stale-pullstoml) | `~/.config/slimemold/` or `rules/` | Days of quiet before stale-PR notices |
| [`stalled-tasks.toml`](#stalled-taskstoml) | `~/.config/slimemold/` or `rules/` | Hours of quiet before stalled-task notices |
| [`standards.toml`](#standardstoml) | `~/.config/slimemold/` or `rules/` | Repository standards check command, staleness and timeout |
| [`strengths.toml`](#strengthstoml) | definitions repo | Equivalent engines across providers for failover and moves |
| [`tasks.toml`](#taskstoml) | `~/.config/slimemold/` or `rules/` | Waiting-task list command, routing map and allowed tags |
| [`updates.toml`](#updatestoml) | `~/.config/slimemold/` or `rules/` | Dependency-update bot logins, protected paths and notices |
| [`usage.toml`](#usagetoml) | `~/.config/slimemold/` or `rules/` | Daily token-usage refresh time, roots and agent groups |
| [`waiting.toml`](#waitingtoml) | `~/.config/slimemold/` or `rules/` | Maintainer words matched in blocked-task hold reasons |
| [`watches.toml`](#watchestoml) | `~/.config/slimemold/` | Built-in watch bounds, allowed repos and version sources |
| [`work.toml`](#worktoml) | `~/.config/slimemold/` or `rules/` | Task-source commands, state names, tags and project owners |
| [`worker-idle.toml`](#worker-idletoml) | `~/.config/slimemold/` or `rules/` | Quiet minutes before idle-spore and silent-spore notices |

## Folders and paths

Slime Mold reads from five places.

| Folder | Default path | What lives here | How to change it |
| --- | --- | --- | --- |
| Definitions repository | set by `agents_dir` in `config.toml` | `AGENTS.md`, optional `APPROVAL.md`, agent folders (`agent.toml`, `AGENTS.md`), `strengths.toml`, `spores/`, `jobs/`, optional `rules/` | `agents_dir` in `config.toml` |
| Rules source | `<repo-root>/rules/` | Up to 24 reviewed rule files installed by `slimemold sync --rules-commit` | Must be `rules/` at the root of the Git repository holding `agents_dir` |
| Config directory | `~/.config/slimemold/` | `config.toml`, `launcher.toml`, `clock-service.toml` (interactive), `watches.toml`, `digest-tasks.toml`, installed or hand-written rule files, `.slimemold-rules/`, and provider records | `XDG_CONFIG_HOME` (changes the parent of `slimemold/`), or per-command `--config` where supported. `--as-clock` uses the real account home. |
| Clock state directory | `~/.local/state/slimemold/clock/` | `history.sqlite3`, `dispatch.sqlite3`, `watches.sqlite3`, `launches/`, `cleanup/runs/`, `resources/`, journals, locks and rule ledgers | `XDG_STATE_HOME` (changes the parent of `slimemold/clock/`), or per-command `--state-dir` where supported. `--as-clock` uses the real account home. |
| Administrator policy | `/etc/slimemold/` | `clock.toml`, `clock-service.toml` (service), `resource-cleanup.toml`, `restart.toml` | Fixed path. Cannot be overridden for service runs. |

Bellhop's configuration defaults to `~/.config/bellhop/config.toml` (under `XDG_CONFIG_HOME`) and
must match `bellhop_config` in `config.toml` for cycle, restart, attach-start and watch commands.
`BELLHOP_RUNTIME_DIR` changes Bellhop's runtime directory.

`slimemold launch` sets `HOME` to the account's real home (except for Antigravity profiles where
the harness home equals `HOME`), and `--as-clock` ignores `HOME` in favour of the real account
home. Use absolute paths in files read inside launched sessions. Where a key accepts `~/`, it
expands against the account's real home.

### How `rules/` and `.slimemold-rules/` work

When you run `slimemold sync --rules-commit FULL_ID`, Slime Mold reads regular files (Git mode
`100644` or `100755`, never symlinks or subdirectories) from `rules/` in that commit and installs
them into `<config_dir>/.slimemold-rules/generation-<id>/`. It updates `.slimemold-rules/current`
atomically and symlinks each managed file in `~/.config/slimemold/` to
`.slimemold-rules/current/<name>`.

Only these 24 filenames are accepted in `rules/`:

`alert-copies.toml`, `alerts.toml`, `attached-idle.toml`, `cleanup.toml`, `digest.toml`,
`leftover-alerts.toml`, `leftover-coverage-alerts.toml`, `pace.toml`, `poll.toml`,
`ready-tasks.toml`, `recipients.toml`, `red-reminders.toml`, `releases.toml`, `resources.toml`,
`reviewed-merges.toml`, `stale-pulls.toml`, `stalled-tasks.toml`, `standards.toml`,
`tasks.toml`, `updates.toml`, `usage.toml`, `waiting.toml`, `work.toml`, `worker-idle.toml`.

Any other filename (including `config.toml`, `digest-tasks.toml`, `launcher.toml` and
`watches.toml`), a symlink or a directory refuses the whole install. Installing refuses to
overwrite a differing unmanaged file (`<file>: unmanaged file differs`) or a managed file whose
bytes changed by hand (`<file>: installed bytes differ from manifest`) unless you pass
`--overwrite-rules`; a removed managed file still in the commit fails with
`managed file was removed by hand`. A file routing to an agent missing from the recipient list or
administrator allowlist refuses the whole install with
`<file>: <agent> missing from clock_recipients` (adding ` in recipients.toml` when that file is the
list) or `<file>: <agent> missing from administrator allowlist`.

Each generation switch replaces `.slimemold-rules/current`, so `poll.toml` resolves to a new file
identity (device, inode, and change time). `slimemold spore claim` and `slimemold spore accept
--merged` compare `accept_merges.revision` before saving; a claim or acceptance spanning a switch
fails once with `the poll configuration changed …` without writing and succeeds when retried.

Rule files that run commands (`attached-idle.toml`, `cleanup.toml`, `digest.toml`, `pace.toml`,
`ready-tasks.toml`, `standards.toml`, `tasks.toml`, `usage.toml`, `work.toml`) are installed whole,
commands included.

## Core and service files

### `config.toml`

- **Where:** `~/.config/slimemold/config.toml` (or `--config FILE`).
- **Who may write:** you (the account owner).
- **Symlink / `rules/`:** read directly; never accepted in `rules/`.
- **Without it:** `sync`, `tick`, `nudge`, `cycle` and most commands that need `agents_dir` fail.
- **Unknown key:** refused.

| Key | Needed | Meaning |
| --- | --- | --- |
| `agents_dir` | yes | Folder holding agent definitions (and optional `spores/`, `jobs/`, `strengths.toml`, `rules/`). |
| `prompt_dir` | yes | Folder where `sync` writes rendered `<agent>.md` prompts (moved to `gone/` when an agent is removed). |
| `bellhop_config` | yes | Path to Bellhop's `config.toml`; `sync` replaces only the block between `# BEGIN slimemold managed agents` and `# END slimemold managed agents`. |
| `default_cwd` | yes | Default working directory for agents that omit `cwd` in `agent.toml`. |
| `launcher_file` | one of `launcher_file` or `wrapper_dir` | Path to `launcher.toml` for the built-in `slimemold launch` entries. |
| `wrapper_dir` | one of `launcher_file` or `wrapper_dir` | Legacy folder holding `fleet-<harness>` wrapper scripts. |
| `program` | no | Explicit path to an installed `slimemold` binary with the `launch` command; default locates the running or `PATH` install (never a checkout's `.venv`). |
| `schedule_file` | no | Path where `sync` writes `jobs.schedule` (JSONL). |
| `clock_recipients` | no | List of valid agent names the clock may message when `recipients.toml` is absent. Ignored (with a warning) when `recipients.toml` is installed. |
| `[homes]` | no | Map from agent program (`claude`, `codex`, `pi`, `antigravity`) to its config directory path. Required for every agent program used by a synced agent. |
| `[nudge]` | no | Keys: `members`, `idle_minutes`, `max_backoff_minutes`, `message`. See [Schedules and the clock](schedules-and-the-clock.md#nudge-keys-and-nudge-event-statuses). |
| `[antigravity_spore]` | no | Enables [Antigravity spores](../origin-handoff.md#configured-startup). Defaults to `[homes].antigravity`, the runtime Python and `agy` on the launch PATH. Optional pins are `home`, `bootstrap_python`, `python_image`, `native_entry`, `native_image` and `launcher_source`. |
| `[fork]` | no | Fork helper paths: optional `ringleader`, `verified`. |

An older build from before `launcher_file` or `[fork]` refuses the whole `config.toml` if either is
present; add them only after deploying a build that supports them, and remove both before rolling
back.

### `launcher.toml`

- **Where:** path named by `launcher_file` in `config.toml` (conventionally `~/.config/slimemold/launcher.toml`), or `--config FILE` passed to `slimemold launch`.
- **Who may write:** you, `root`, or the owner of the Slime Mold install. Both the file and its parent folder must not be group- or world-writable.
- **Symlink / `rules/`:** must be a regular file with a single hard link (`O_NOFOLLOW`, `st_nlink == 1`); never accepted in `rules/`.
- **Without it:** `slimemold launch` fails and refuses to start any agent program.
- **Unknown key:** refused at every level (top level, `[injector]`, agent-program tables, `[spore_sandbox]`, `[spore_sandbox.nono]`, `[spore_sandbox.profiles.<name>]`).

| Key / Table | Needed | Meaning |
| --- | --- | --- |
| `hold_log` | no | Absolute or `~/` path for the hold log. |
| `path_first` | no | List of directories prepended to `PATH` (no `:` in entries). |
| `path_last` | no | List of directories appended to `PATH` (default `["/usr/bin", "/bin", "/usr/sbin", "/sbin"]`). |
| `pass` | no | List of caller environment variable names passed through. `LC_*` is allowed here. |
| `[env]` | no | Fixed `NAME = "value"` environment variables (`~/` expanded). |
| `[injector]` | no | Optional secret injector table; keys below. |
| `[claude]`, `[codex]`, `[pi]`, `[antigravity]`, `[opencode]` | per program | Agent-program tables; keys below. |
| `[spore_sandbox]` | no | Spore sandbox configuration; keys below. |

`[injector]` keys: `command` (required non-empty list, `command[0]` absolute), `[injector.env]`
(fixed map), `store` and `store_variable` (must appear together; `store` must be a regular,
non-symlink file writable only by its owner), `forbidden_stores` (list of paths; requires `store`),
`forbid_caller_store` (boolean, default `false`; requires `store`).

- `[opencode]` configures manual launches and [OpenCode spores](spores-and-levels.md#opencode-spores).
  For dispatch, set `launcher_file` in `config.toml` and point `[opencode].home` at an existing
  directory.

Agent-program table keys (`[claude]`, `[codex]`, `[pi]`, `[antigravity]`, `[opencode]`): `home`
(required absolute or `~/` path), `required_secrets` (list), `optional_secrets` (list), `env`
(fixed map). `LC_*` is refused in `required_secrets` and `optional_secrets` because it always
passes; a variable cannot appear in both lists. Extra keys:

- `[codex]`: `trusted_clone_roots` (list of absolute or `~/` paths without `..`).
- `[antigravity]` requires `fleet_root` and `hooklinesinker` paths. The optional `startup_hook`
  (non-empty printable string) defaults to the SessionStart command from
  `slimemold integration export antigravity`. Each explicit settings table replaces its whole
  default. `required_settings` defaults to `{ enableTerminalSandbox = true }` and `{}` requires
  no settings. `permanent_settings` defaults to `{ enableTerminalSandbox = false }` and accepts
  a JSON-serializable table. Set it to `{}` to pass an empty override. The launch environment
  defaults to `AGENT_HARNESS = "antigravity"` and `AGY_CLI_DISABLE_AUTO_UPDATE = "true"`.
  Set either in `[antigravity.env]` to override it.

`[spore_sandbox]` keys: `root` (required path), `[spore_sandbox.repositories]` (maps lowercase
project name to clone path or address; `~/` expanded), `[spore_sandbox.profiles]` (maps lowercase
profile name to `"nono"`, `{ sandbox = "nono", save_login = bool, secrets = [...] }`, or an argv
list with absolute `command[0]` containing `{workdir}` and optional `{session_dir}`), and optional
`[spore_sandbox.nono]` (required if any profile uses `"nono"`): `program` (required path), `tools`
(subset of `cargo`, `npm`, `pnpm`, `swift`, `mise`, `gh`, `uv`, `browser`, `caches`), `write`,
`read_protected`, `deny_read` (path lists), `codex_auth_dir` (optional path to an existing spore-only
Codex sign-in directory), and `env` (fixed map; refuses `TMUX_TMPDIR` and `CLAUDE_CODE_SANDBOXED`).

`"nono"` supports Claude Code, Codex and Pi. `save_login` is Pi-only, and custom sandbox commands
accept `{session_dir}` for Claude Code and Pi only. For a `"nono"` Codex profile, set `[codex].home`
to match `[homes].codex` in the sync config. A saved sign-in requires a separate, owned mode `0700`
directory with a file-store `auth.json`. See
[sign-in for sandboxed Codex spores](secrets.md#sign-in-for-sandboxed-codex-spores).

**Reserved variables and overlap rules:** `HOME`, `PATH`, `SSH_AUTH_SOCK`,
`OPENCODE_CONFIG_CONTENT`, `SLIMEMOLD_*`, `PRATFALL_RUN_LOG`, `TMUX`, `TMUX_PANE`, the five
agent-program home variables (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `PI_CODING_AGENT_DIR`,
`ANTIGRAVITY_HOME`, `OPENCODE_CONFIG_DIR`) and the fixed caller variables (`USER`, `LOGNAME`,
`SHELL`, `LANG`, `TERM`, `TMPDIR`, `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `XDG_STATE_HOME`,
`XDG_CACHE_HOME`, `BELLHOP_RUNTIME_DIR`, `BELLHOP_HOOKLINESINKER`) cannot be set in `pass`, `[env]`,
`[injector.env]`, `[<program>.env]`, secret lists or `store_variable`.

Variable sources are checked for overlap as follows:

- `[injector.env]` may overlap `[env]`, `[<program>.env]` and `[spore_sandbox.nono.env]` (it goes
  only to the injector process, while the others go to the agent program process).
- `[injector.env]` may **not** overlap `pass`, `required_secrets`/`optional_secrets`, or
  `store_variable`.
- Every other pair among `pass`, `[env]` + `[<program>.env]`, secrets, `store_variable` and
  `[spore_sandbox.nono.env]` may **not** overlap.

See [Secrets](secrets.md), [Sandboxes and private projects](sandboxes-and-private-projects.md) and
[Agent programs](agent-programs.md) for usage.

### `clock-service.toml`

- **Where:** `/etc/slimemold/clock-service.toml` under `--as-clock` and `clock plist` default;
  `~/.config/slimemold/clock-service.toml` for interactive `clock run` (or `--config FILE`).
- **Who may write:** under `--as-clock`, `root` or the protected installation owner (every parent
  folder must also be protected from writes by the service account and others). Interactive runs
  allow this user, `root`, or the installation owner.
- **Symlink / `rules/`:** must be a regular file with one hard link (`O_NOFOLLOW`, `st_nlink == 1`,
  max 64 KiB); never accepted in `rules/`.
- **Without it:** `clock run` and `clock plist` fail.
- **Unknown key:** refused at every level.

| Key / Table | Default | Rule |
| --- | --- | --- |
| `path` | `["/usr/bin", "/bin", "/usr/sbin", "/sbin"]` | Non-empty list of absolute directories without `:` |
| `alert_command` | unset | Absolute executable path without `..`, exported as `SLIMEMOLD_ALERT_COMMAND` |
| `log_dir` | `"~/Library/Logs/slimemold"` | Absolute or `~/` path (baked into plist; reload plist on change) |
| `session_type` | `"Background"` | `Aqua`, `Background`, `LoginWindow`, `StandardIO`, or `System` (baked into plist) |
| `drain_limit_secs` | `300` | Integer `>= 1`. The plist requests `ExitTimeOut = drain_limit_secs + 30` seconds. Check the loaded `exit timeout` with `launchctl print` before a stop. It can be shorter. |
| `replaces` | `[]` | Extra launchd labels treated as conflicts (no leading `.`, no `..`) |
| `[injector]` | unset | Same schema as `launcher.toml` `[injector]` |
| `[jobs.tick]` | `interval_secs = 300`, `timeout_secs = 1800` | Also accepts `required_secrets`, `optional_secrets` (needs `[injector]`) |
| `[jobs.nudge]` | `timeout_secs = 300` | Also accepts `required_secrets`, `optional_secrets` (needs `[injector]`) |
| `[jobs.poll]` | `interval_secs = 300`, `timeout_secs = 180`, `wait_for_tick_secs = 300` | `wait_for_tick_secs >= 0`; also accepts secret lists |
| `[jobs.resources]` | `interval_secs = 60`, `timeout_secs = 45`, `nice = 5`, `low_priority_io = true` | `nice` integer `0`–`20`; also accepts secret lists |
| `[jobs.waiting]` | `enabled = true` | Also accepts secret lists |
| `[jobs.models]` | disabled | Active only when table is present and names `ARTIFICIAL_ANALYSIS_KEY`; defaults `interval_secs = 86400`, `timeout_secs = 120`; also accepts secret lists |
| `[[timed_jobs]]` | `[]` | Extra lanes; keys below |

`[[timed_jobs]]` keys: `name` (required lowercase fleet name, unique, not colliding with built-in
job names; `models` is reserved only when `[jobs.models]` is present), `argv` (required non-empty
list, `argv[0]` absolute), `interval_secs` (required integer `>= 1`), `timeout_secs` (required
integer `>= 1`), `log_file` (optional plain filename without `/` or `..`), `nice` (default `0`,
`0`–`20`), `low_priority_io` (default `false`), `when_exists` (optional absolute or `~/` path),
`[timed_jobs.env]` (fixed map; refuses `HOME`, `SSH_AUTH_SOCK`, `SLIMEMOLD_*`), `required_secrets`,
`optional_secrets`.

See [Schedules and the clock](schedules-and-the-clock.md#4-run-the-clock-as-a-service) and
[`docs/clock-service.example.toml`](../clock-service.example.toml).

### `/etc/slimemold/clock.toml`

- **Where:** `/etc/slimemold/clock.toml` (fixed path).
- **Who may write:** `root` only. `/etc`, `/etc/slimemold` and the file must not be group- or
  world-writable.
- **Symlink / `rules/`:** regular file only (`O_NOFOLLOW`); never in `rules/`.
- **Without it:** `policy start-check` prints `unavailable` (exit `69`); `--as-clock`
  and `launch` refuse to start.
- **Unknown key:** refused. At least one of `clock_recipients` or `pause_marker` is required.

| Key | Needed | Rule |
| --- | --- | --- |
| `clock_recipients` | one of the two | Non-empty list of valid agent names capping what the clock may contact |
| `pause_marker` | one of the two | Absolute file path (no `..`, no trailing `/` or `/.`) checked for pauses and shutdown requests |

See [Pausing and stopping](pausing-and-stopping.md) and
[Schedules and the clock](schedules-and-the-clock.md).

### `/etc/slimemold/resource-cleanup.toml`

- **Where:** `/etc/slimemold/resource-cleanup.toml` (fixed path).
- **Who may write:** `root` only; every parent folder must be non-writable by the service account
  (checked with macOS extended write ACLs as well).
- **Symlink / `rules/`:** regular file only (`O_NOFOLLOW`); never in `rules/`.
- **Without it:** stopping an exclusive workload through `resources follow --disposition exclusive`
  is refused.
- **Unknown key:** refused.

| Key | Needed | Rule |
| --- | --- | --- |
| `monitor` | yes (only key) | Valid agent name matching `monitor` in `resources.toml` |

See [Housekeeping](housekeeping.md#machine-resources-and-disk-space-in-full).

### `/etc/slimemold/restart.toml`

- **Where:** `/etc/slimemold/restart.toml` (fixed path).
- **Who may write:** `root` only; every parent folder must be non-writable by the service account
  (checked with macOS extended write ACLs as well).
- **Symlink / `rules/`:** regular file only (`O_NOFOLLOW`); never in `rules/`.
- **Without it:** only a person at a terminal outside any bound agent session may run
  `slimemold restart --apply`.
- **When damaged or unprotected:** refuses agents with the reason; does not stop the clock or a
  person at a terminal.
- **Unknown key:** refused.

| Key | Needed | Rule |
| --- | --- | --- |
| `callers` | yes (only key) | Non-empty list of valid agent names allowed to restart one other agent on the recipient list |

See [Day-to-day operation](day-to-day-operation.md#6-restart-one-agent).

### Pause marker

- **Where:** path set by `pause_marker` in `/etc/slimemold/clock.toml`.
- **Who may write:** `root` (typically via `slimemold-fleet`). Every directory along the path must
  not be owned or writable by the service account or group/others.
- **Symlink / `rules/`:** regular file only (`O_NOFOLLOW`); never in `rules/`.
- **Without it:** starts are `allowed` (assuming `/etc/slimemold/clock.toml` is valid).
- **Unknown key:** ignored whether or not `request` is present. When `request` is present, it must
  equal `"shutdown"` and carry valid `id` and `at`.

Any file at `pause_marker` pauses new starts. To also ask bound sessions on the recipient list to
save and exit, write one JSON object of at most 4,096 bytes readable by the clock account and not
owned or writable by it or group/others:

| Field | Needed | Rule |
| --- | --- | --- |
| `request` | yes (for shutdown) | Must be `"shutdown"`. Any other value is refused and asks nothing. |
| `id` | with `request` | 32 lowercase hexadecimal digits, new per request. |
| `at` | with `request` | Non-negative Unix timestamp in whole seconds (not in the future; valid for 12 hours). |

See [Pausing and stopping](pausing-and-stopping.md) and [`watchdog/README.md`](../../watchdog/README.md).

### `jobs.schedule`

- **Where:** path set by `schedule_file` in `config.toml`.
- **Who may write:** `slimemold sync` (refuses to overwrite a file missing the
  `# Generated by slimemold sync` header).
- **Symlink / `rules/`:** refuses symlinks; never in `rules/`.
- **Without it:** `tick` runs no scheduled agent launches or restarts.
- **Unknown key:** row fails validation and is reported as an error.

Fields: `agent`, `action`, `cron`, optional `only_idle`. See
[Schedules and the clock](schedules-and-the-clock.md#schedule-file-jobsschedule-json-rows).

### `watches.toml`

- **Where:** `~/.config/slimemold/watches.toml` (beside `config.toml`).
- **Who may write:** you (the account owner).
- **Symlink / `rules/`:** regular file only (`follow=False`, max 64 KiB); never in `rules/`.
- **Without it:** watches stay off (`watch` commands report disabled/unavailable).
- **Unknown key:** refused.

Keys: `enabled`, `min_interval_seconds`, `max_interval_seconds`, `default_interval_seconds`,
`max_ttl_seconds`, `check_timeout_seconds`, `tick_budget_seconds`, `max_checks_per_tick`,
`max_deliveries_per_tick`, `max_active_watches`, `max_active_per_owner`, `max_history_entries`,
`max_consecutive_errors`, `max_delivery_attempts`, `retry_delay_seconds`, `allowed_repos`,
`[version_sources.<name>]` (`command`, `prefix`). See
[Jobs, triggers and watches](jobs-triggers-and-watches.md#watchestoml-keys-and-bounds).

## Definitions repository files

These files live under `agents_dir` (from `config.toml`). Slime Mold reads them with symlink
checks and refuses symlinks for all of them.

### `AGENTS.md`

- **Where:** at the root of `agents_dir`, in intermediate folders, and in each agent folder.
- **Who may write:** you (via your definitions repository).
- **Symlink / `rules/`:** regular UTF-8 files only; never in `rules/`.
- **Without it:** an agent without any `AGENTS.md` gets an empty prompt.

`sync` concatenates root `AGENTS.md`, `APPROVAL.md` (if present), intermediate folder `AGENTS.md`
files, and the agent's own `AGENTS.md` into `<prompt_dir>/<agent>.md`. See [Agents](agents.md).

### `APPROVAL.md`

- **Where:** optional file at the root of `agents_dir`.
- **Who may write:** you (via your definitions repository).
- **Symlink / `rules/`:** regular UTF-8 file only; never in `rules/`.
- **Without it:** skipped when building agent, spore and job prompts.

Included immediately after root `AGENTS.md` in agent, spore and job prompts. See [Agents](agents.md).

### `agent.toml`

- **Where:** `<agents_dir>/.../<name>/agent.toml` (`<name>` is the lowercase agent name).
- **Who may write:** you (via your definitions repository).
- **Symlink / `rules/`:** regular file only; never in `rules/`.
- **Without it:** a folder without `agent.toml` is not an agent.
- **Unknown key:** refused.

| Key | Needed | Rule |
| --- | --- | --- |
| `harness` | yes | `claude`, `codex`, `pi`, or `antigravity`. |
| `model` | yes | Non-empty printable string. For `pi`, must be `provider/model`. |
| `effort` | yes | Non-empty printable string. |
| `cwd` | no | Working directory override (default: `default_cwd` in `config.toml`). |
| `strength` | no | Row name in `strengths.toml` used when failing over or moving between providers. |
| `managed_start` | no | Boolean (default `false`). When `true`, `sync` writes `wake_command` and Slime Mold routes every start of the agent through `slimemold start`. Requires `launcher_file` without `wrapper_dir`. See [Managed start](agents.md#managed-start). |

Scheduling keys (`wake`, `wake_days`, `keepalive`, `restart`, `restart_only_idle`): see
[Schedules and the clock](schedules-and-the-clock.md#agenttoml-scheduling-keys).

### `strengths.toml`

- **Where:** `<agents_dir>/strengths.toml`.
- **Who may write:** you (via your definitions repository).
- **Symlink / `rules/`:** regular file only; never in `rules/`.
- **Without it:** agents have no fallback engines for provider outages or nightly moves.
- **Unknown key:** top-level keys are row names; provider tables inside each row accept only
  `harness`, `model`, `effort`.

Each row `[<row>.<provider>]` defines one engine per provider. Every row in the file must list the
exact same set of provider names, and each engine's derived provider (`claude` → `anthropic`,
`codex` → `openai`, `antigravity` → `google`, `pi` → prefix before `/`) must match `<provider>`.
See [Usage and limits](usage-and-limits.md).

### `spores/profiles.toml`

- **Where:** `<agents_dir>/spores/profiles.toml`.
- **Who may write:** you (via your definitions repository).
- **Symlink / `rules/`:** regular file only; never in `rules/`.
- **Without it:** `dispatch --profile` and `spores/levels.toml` cannot find profiles.
- **Unknown key:** each profile table accepts only the keys below.

| Key | Needed | Rule |
| --- | --- | --- |
| `harness` | yes | `claude`, `codex`, `pi`, `antigravity`, or `opencode`. |
| `model` | yes | Non-empty printable string (`provider/model` for `pi` and `opencode`). |
| `effort` | yes | Non-empty printable string. For OpenCode, use `none` or a variant name. |
| `trains_on_requests` | no | Boolean (default `true`); checked against `spores/projects.toml`. |

Top-level keys are lowercase fleet profile names. See [Spores and levels](spores-and-levels.md).

### `spores/levels.toml`

- **Where:** `<agents_dir>/spores/levels.toml`.
- **Who may write:** you (via your definitions repository).
- **Symlink / `rules/`:** regular file only; never in `rules/`.
- **Without it:** `dispatch --level` and `jobs/` fail; only `dispatch --profile` works.
- **Unknown key:** top-level keys are lowercase level names; keys inside each level table are
  subscription/provider names mapped to profile names from `spores/profiles.toml`.

Every level must name at least one subscription, and each referenced profile's provider must match
the subscription key. See [Spores and levels](spores-and-levels.md).

### `spores/projects.toml`

- **Where:** `<agents_dir>/spores/projects.toml`.
- **Who may write:** you (via your definitions repository).
- **Symlink / `rules/`:** regular file only; never in `rules/`.
- **Without it:** no project privacy gate is applied to spores and job sessions.
- **Unknown key:** refused.

| Key | Needed | Rule |
| --- | --- | --- |
| `allow_own_private` | no | Boolean (default `false`). When `true`, profiles with `trains_on_requests = true` may run on `own_private` projects. |
| `[projects]` | no | Maps lowercase project name to `"open_source"`, `"own_private"`, or `"client"`. |

When `launcher.toml` defines `[spore_sandbox.repositories]`, every project listed in
`spores/projects.toml` must also appear there. Projects not listed in `[projects]` default to
`"client"`. See [Sandboxes and private projects](sandboxes-and-private-projects.md).

### `job.toml`

- **Where:** `<agents_dir>/jobs/<name>/job.toml` (beside `brief.md`, with shared role file
  `<agents_dir>/jobs/AGENTS.md`).
- **Who may write:** you (via your definitions repository).
- **Symlink / `rules/`:** regular directory and regular UTF-8 files only; symlinks refused for
  `jobs/`, `jobs/AGENTS.md`, `<name>/`, `job.toml` (max 64 KiB) and `brief.md` (max 16 KiB).
- **Without `jobs/`:** scheduled and triggered jobs are off.
- **Unknown key:** refused in `job.toml` and `[trigger]`.

`job.toml` keys: `level`, `project`, `priority`, `limit`, `cron`, `[trigger]` (`every`, `command`,
`at_once`, `after_job`, `min_items`, `max_wait_minutes`, `max_items`). See
[Jobs, triggers and watches](jobs-triggers-and-watches.md#defining-jobs-jobtoml-and-jobs).

## Rule files (`~/.config/slimemold/` and `rules/`)

Every file in this section is accepted in `rules/` via `slimemold sync --rules-commit`. Unless
noted otherwise, a file in `~/.config/slimemold/` may be a regular file or a symlink (such as the
link created by `sync --rules-commit`).

### `alert-copies.toml`

- **Where:** `~/.config/slimemold/alert-copies.toml` (or `rules/alert-copies.toml`).
- **Who may write:** you (or `sync --rules-commit`).
- **Symlink / `rules/`:** accepts symlinks; allowed in `rules/`.
- **Without it:** no alert copies are sent to agents.
- **Unknown key:** refused.

| Key | Needed | Rule |
| --- | --- | --- |
| `agents` | yes (only key) | List of distinct valid agent names (must be on the recipient list to receive copies). |

See [Alerts and the daily digest](alerts-and-the-daily-digest.md#copies-for-agents-in-full).

### `alerts.toml`

- **Where:** `~/.config/slimemold/alerts.toml` (or `rules/alerts.toml`).
- **Who may write:** you (or `sync --rules-commit`).
- **Symlink / `rules/`:** accepts symlinks; allowed in `rules/`.
- **Without it:** room alerts are not sent.
- **Unknown key:** refused.

| Key | Needed | Rule |
| --- | --- | --- |
| `room` | yes (only key) | Valid room name passed to the alert sender. |

See [Alerts and the daily digest](alerts-and-the-daily-digest.md).

### `attached-idle.toml`

- **Where:** `~/.config/slimemold/attached-idle.toml` (or `rules/attached-idle.toml`).
- **Who may write:** you (or `sync --rules-commit`).
- **Symlink / `rules/`:** accepts symlinks (max 4 KiB); allowed in `rules/`.
- **Without it:** idle side sessions and forks are not ended automatically.
- **Unknown key:** refused.

| Key | Needed | Rule |
| --- | --- | --- |
| `idle_hours` | yes | Integer `>= 1`. |
| `exclusion_command` | no | Non-empty argv list returning JSON with boolean `"excluded"`. `exclusion_command[0]` must be an absolute path without `..`, and remaining arguments must include `{session}` as its own argument exactly once. |

See [Day-to-day operation](day-to-day-operation.md) and
[Alerts and the daily digest](alerts-and-the-daily-digest.md).

### `cleanup.toml`

- **Where:** `~/.config/slimemold/cleanup.toml` (or `rules/cleanup.toml`, or `--config FILE`).
- **Who may write:** you (or `sync --rules-commit`).
- **Symlink / `rules/`:** accepts symlinks (dangling symlink is an error, not missing); max 64 KiB; allowed in `rules/`.
- **Without it:** `cleanup run` prints `unconfigured` and exits `0`.
- **Unknown key:** refused.

Keys: `mode`, `at`, `zone`, `work_roots`, `clone_roots`, `scratch_roots`, `worktree_min_age_hours`,
`scratch_min_age_hours`, `[[exact_targets]]` (`path`, `dev`, `ino`, `kind`). See
[Housekeeping](housekeeping.md#cleanup-in-full).

### `digest.toml`

- **Where:** `~/.config/slimemold/digest.toml` (or `rules/digest.toml`).
- **Who may write:** you (or `sync --rules-commit`).
- **Symlink / `rules/`:** accepts symlinks; allowed in `rules/`.
- **Without it:** no daily digest is sent.
- **Unknown key:** refused, except old keys `backlog`, `watch`, `next`, `rate_limit_sessions` (and
  inside `[tasks]`: `plan_command`, `surplus_command`, `owner_field`, `order_field`), which are
  ignored with an `old-key-ignored` log event. A faulty `[kinds]` is refused in `rules/`; in a
  hand-written file it is ignored with a `kinds-ignored` log event.

Keys: `room`, `at`, `markdown`, `text_job`, `[tasks]` (`finished_command`, optional `asked_field`,
`asked_value`), `[kinds]` (up to 10 of `name = "Label"`). See
[Alerts and the daily digest](alerts-and-the-daily-digest.md#daily-digest-in-full).

### `digest-tasks.toml`

- **Where:** `~/.config/slimemold/digest-tasks.toml`.
- **Who may write:** you (hand-written only).
- **Symlink / `rules/`:** regular file only (`follow=False`, max 48 KiB); **refused** in `rules/`.
- **Without it:** only `[tasks]` in `digest.toml` supplies digest task counts.
- **Unknown key:** refused, except old keys `plan_command`, `surplus_command`, `owner_field` and
  `order_field`, which are ignored with an `old-key-ignored` log event.

Read only when `digest.toml` has no `[tasks]` table; otherwise ignored with `old-task-file-ignored`.
Keys (same as `[tasks]` without the table header): `finished_command`, optional `asked_field`,
`asked_value`. See
[Alerts and the daily digest](alerts-and-the-daily-digest.md#daily-digest-in-full).

### `leftover-alerts.toml`

- **Where:** `~/.config/slimemold/leftover-alerts.toml` (or `rules/leftover-alerts.toml`).
- **Who may write:** you (or `sync --rules-commit`).
- **Symlink / `rules/`:** accepts symlinks (max 1 KiB); allowed in `rules/`.
- **Without it:** leftover-session alerts are off.
- **Unknown key:** refused.

| Key | Needed | Rule |
| --- | --- | --- |
| `enabled` | yes (only key) | Boolean (`true` or `false`). |

See [Alerts and the daily digest](alerts-and-the-daily-digest.md#leftover-sessions-in-full).

### `leftover-coverage-alerts.toml`

- **Where:** `~/.config/slimemold/leftover-coverage-alerts.toml` (or `rules/leftover-coverage-alerts.toml`).
- **Who may write:** you (or `sync --rules-commit`).
- **Symlink / `rules/`:** accepts symlinks (max 1 KiB); allowed in `rules/`.
- **Without it:** leftover-session coverage alerts are off.
- **Unknown key:** refused.

| Key | Needed | Rule |
| --- | --- | --- |
| `enabled` | yes (only key) | Boolean (`true` or `false`). |

See [Alerts and the daily digest](alerts-and-the-daily-digest.md#leftover-session-coverage-in-full).

### `pace.toml`

- **Where:** `~/.config/slimemold/pace.toml` (or `rules/pace.toml`, or `--config FILE`).
- **Who may write:** you (or `sync --rules-commit`).
- **Symlink / `rules/`:** accepts symlinks (dangling symlink is an error); max 64 KiB; allowed in `rules/`.
- **Without it:** pacing is off; `pace --json` sets `subscriptions` to `null`.
- **Unknown key:** refused in top level, `[subscriptions.NAME]`, `[notices]`, `[move]` and `[use_up]`.

Keys: `command`, `zone`, `day_start`, `max_age_minutes`, `alert_after_minutes`,
`[subscriptions.NAME]` (`provider`, `account`, `weekly`, `monthly`, `slow`, `stop`, `short`,
`short_limit`, `surplus`, `surplus_end`, `reserve`), `[notices]` (`slow`, `stop`, `ok`, `exempt`,
`skip_at_stop`), `[move]` (`at`, `latest`, `leave`, `back`, `stay`, `out_at`), `[use_up]` (`hours`, `leave`). See
[Usage and limits](usage-and-limits.md#pacetoml).

### `poll.toml`

- **Where:** `~/.config/slimemold/poll.toml` (or `rules/poll.toml`, or `--config FILE`).
- **Who may write:** you (or `sync --rules-commit`).
- **Symlink / `rules/`:** accepts symlinks; allowed in `rules/`.
- **Without it:** GitHub poll and `waiting` collection are off.
- **Unknown key:** refused in top level and `[repo."owner/name"]`.

Keys: `dev`, `review`, `maintainer`, `alerts_room`, `maintainer_notices` (boolean, default `true`; older builds refuse `poll.toml` as an unknown key on rollback), `commit_emails`, `[reviewers]`,
`[repo."owner/name"]` (`lead`, `owners`, `review`, `requested`, `merged`, `ignored_status`,
`ignored_workflows`). See [GitHub poll](github-poll.md#polltoml-keys).

### `ready-tasks.toml`

- **Where:** `~/.config/slimemold/ready-tasks.toml` (or `rules/ready-tasks.toml`).
- **Who may write:** you (or `sync --rules-commit`).
- **Symlink / `rules/`:** accepts symlinks (max 48 KiB); allowed in `rules/`.
- **Without it:** ready-task notices are off.
- **Unknown key:** refused in top level and `[pace]`.

Keys: `list_command`, `owner_field`, `absent_minutes`, optional `[pace]` (`priority_field` with either
`slow`, `stop` and optional `ok` for the owner's own subscription, or `dispatch_high` for room on any
subscription that could take a spore). See
[Tasks and open work](tasks-and-open-work.md#ready-tasks-ready-taskstoml-in-full).

### `recipients.toml`

- **Where:** `~/.config/slimemold/recipients.toml` (or `rules/recipients.toml`).
- **Who may write:** you (via `sync --rules-commit`).
- **Symlink / `rules/`:** accepts **only** the managed link `.slimemold-rules/current/recipients.toml` (or a regular file); any other symlink is refused. Allowed in `rules/`.
- **Without it:** interactive runs use `clock_recipients` in `config.toml` (empty if unset). Service
  runs (`--as-clock`) use `clock_recipients` from `/etc/slimemold/clock.toml` if present, and fail
  until `recipients.toml` exists if `/etc/slimemold/clock.toml` has no list. A damaged file always
  raises and never falls back.
- **Unknown key:** refused.

| Key | Needed | Rule |
| --- | --- | --- |
| `clock_recipients` | yes (only key) | Non-empty list of valid agent names. |

See [Schedules and the clock](schedules-and-the-clock.md#2-set-the-recipient-list).

### `red-reminders.toml`

- **Where:** `~/.config/slimemold/red-reminders.toml` (or `rules/red-reminders.toml`).
- **Who may write:** you (or `sync --rules-commit`).
- **Symlink / `rules/`:** accepts symlinks; allowed in `rules/`.
- **Without it:** red reminders are off.
- **Unknown key:** refused.

| Key | Needed | Rule |
| --- | --- | --- |
| `remind_days` | yes (only key) | Integer `>= 1`. |

See [GitHub poll](github-poll.md#red-reminders).

### `releases.toml`

- **Where:** `~/.config/slimemold/releases.toml` (or `rules/releases.toml`).
- **Who may write:** you (or `sync --rules-commit`).
- **Symlink / `rules/`:** accepts symlinks; allowed in `rules/`.
- **Without it:** no notice that a release is due. The digest's `Released` section does not need it.
- **Unknown key:** refused.

| Key | Needed | Rule |
| --- | --- | --- |
| `commits` | yes | Integer `>= 1`. |
| `days` | yes | Integer `>= 1`. |
| `min_days_between` | yes | Integer `>= 1`. |
| `remind_days` | yes | Integer `>= 1`. |
| `repos` | yes | Non-empty list of different `owner/name` repositories. |

See [GitHub poll](github-poll.md#due-releases) and the
[example file](../../examples/project-leads/config/releases.toml).

### `resources.toml`

- **Where:** `~/.config/slimemold/resources.toml` (or `rules/resources.toml`, or `--config FILE`).
- **Who may write:** you (or `sync --rules-commit`).
- **Symlink / `rules/`:** accepts symlinks (dangling symlink is an error); max 4 KiB; allowed in `rules/`.
- **Without it:** monitor wakes and disk thresholds are off (`resources disk` reports raw figures only).
- **Unknown key:** refused at top level, `[disk]` and `[[disk.build_tiers]]`.

Keys: `monitor`, optional `[disk]` (`path`, `available_warning_gib`, `free_floor_gib`,
`window_seconds`, `build_tiers` with `start_free_gib`, `stop_free_gib`, `start_available_gib`,
`stop_available_gib`). See [Housekeeping](housekeeping.md#machine-resources-and-disk-space-in-full).

### `reviewed-merges.toml`

- **Where:** `~/.config/slimemold/reviewed-merges.toml` (or `rules/reviewed-merges.toml`).
- **Who may write:** you (or `sync --rules-commit`).
- **Symlink / `rules/`:** accepts symlinks; allowed in `rules/`.
- **Without it:** reviewed-merge summaries are off.
- **Unknown key:** refused.

| Key | Needed | Rule |
| --- | --- | --- |
| `maintainer_label` | yes (only key) | Non-empty trimmed label (no leading/trailing whitespace). |

See [GitHub poll](github-poll.md#reviewed-merge-summaries).

### `stale-pulls.toml`

- **Where:** `~/.config/slimemold/stale-pulls.toml` (or `rules/stale-pulls.toml`).
- **Who may write:** you (or `sync --rules-commit`).
- **Symlink / `rules/`:** accepts symlinks; allowed in `rules/`.
- **Without it:** stale-PR notices are off.
- **Unknown key:** refused.

| Key | Needed | Rule |
| --- | --- | --- |
| `quiet_days` | yes (only key) | Integer `>= 1`. |

See [GitHub poll](github-poll.md#stale-pull-requests).

### `stalled-tasks.toml`

- **Where:** `~/.config/slimemold/stalled-tasks.toml` (or `rules/stalled-tasks.toml`).
- **Who may write:** you (or `sync --rules-commit`).
- **Symlink / `rules/`:** follows symlinks to a regular file (max 4 KiB); allowed in `rules/`.
- **Without it:** stalled-task notices are off.
- **Unknown key:** refused.

| Key | Needed | Rule |
| --- | --- | --- |
| `quiet_hours` | yes (only key) | Integer `>= 1`. |

See [Tasks and open work](tasks-and-open-work.md#stalled-tasks-stalled-taskstoml-in-full).

### `standards.toml`

- **Where:** `~/.config/slimemold/standards.toml` (or `rules/standards.toml`, or `--config FILE`).
- **Who may write:** you (or `sync --rules-commit`).
- **Symlink / `rules/`:** accepts symlinks (dangling symlink is an error); max 64 KiB; allowed in `rules/`.
- **Without it:** `standards` reports unconfigured.
- **Unknown key:** refused.

Keys: `command`, `stale_after_days`, `timeout_seconds`. See
[Housekeeping](housekeeping.md#project-standards-in-full).

### `tasks.toml`

- **Where:** `~/.config/slimemold/tasks.toml` (or `rules/tasks.toml`).
- **Who may write:** you (or `sync --rules-commit`).
- **Symlink / `rules/`:** accepts symlinks (max 48 KiB); allowed in `rules/`.
- **Without it:** waiting-task notices are off.
- **Unknown key:** refused.

Keys: `list_command`, `area_field`, `recipients`, `triage_recipient`, `allowed_tags`. See
[Tasks and open work](tasks-and-open-work.md#waiting-tasks-taskstoml-in-full).

### `updates.toml`

- **Where:** `~/.config/slimemold/updates.toml` (or `rules/updates.toml`).
- **Who may write:** you (or `sync --rules-commit`).
- **Symlink / `rules/`:** accepts symlinks; allowed in `rules/`.
- **Without it:** dependency-update checks are off (and existing `updates.json` is removed).
- **Unknown key:** refused.

| Key | Needed | Default | Rule |
| --- | --- | --- | --- |
| `bots` | yes | — | List of GitHub bot logins whose PRs count. |
| `protected` | no | `[".github/workflows/"]` | List of path prefixes belonging to `maintainer`. |
| `notify` | no | `false` | Boolean; enables `update-red` and `update-stuck` direct messages. |

See [GitHub poll](github-poll.md#dependency-updates).

### `usage.toml`

- **Where:** `~/.config/slimemold/usage.toml` (or `rules/usage.toml`, or `--config FILE`).
- **Who may write:** you (or `sync --rules-commit`).
- **Symlink / `rules/`:** accepts symlinks (dangling symlink is an error); max 64 KiB; allowed in `rules/`.
- **Without it:** daily usage refresh is off (`usage refresh` reports `unconfigured`).
- **Unknown key:** refused.

Keys: `at`, `recheck_at`, `zone`, `[roots]`, `paused`, `timeout_seconds`, `max_output_bytes`,
`ringleader`, `[agent_groups]`. See [Usage and limits](usage-and-limits.md#usagetoml).

### `waiting.toml`

- **Where:** `~/.config/slimemold/waiting.toml` (or `rules/waiting.toml`).
- **Who may write:** you (or `sync --rules-commit`).
- **Symlink / `rules/`:** accepts symlinks (max 48 KiB); allowed in `rules/`.
- **Without it:** `waiting_for_maintainer` matches only `maintainer_tag` tasks and review-requested
  PRs (no `wait` matches on `hold_reason`).
- **Unknown key:** refused.

| Key | Needed | Rule |
| --- | --- | --- |
| `maintainer_names` | yes (only key) | List of non-empty strings matched as whole words (case-insensitive) in blocked tasks' hold reasons. |

See [Tasks and open work](tasks-and-open-work.md#what-waits-for-the-maintainer).

### `work.toml`

- **Where:** `~/.config/slimemold/work.toml` (or `rules/work.toml`).
- **Who may write:** you (or `sync --rules-commit`).
- **Symlink / `rules/`:** accepts symlinks (dangling symlink is an error); max 48 KiB; allowed in `rules/`.
- **Without it:** `work` reports `tasks` as `unconfigured`.
- **Unknown key:** refused.

Keys: `list_command`, `owner_field`, `hold_field`, `link_field`, `step_field`, `in_progress_states`,
`blocked_states`, `maintainer_tag`, `decision_tag`, `parked_tag`, `confirm_tag`, `push_tag`,
`asked_by_field`, `detail_field`, `answer_command`, `answer_fallback`, `text_command`,
`stale_after_days`, `extra_owners`, `[projects]`. See
[Tasks and open work](tasks-and-open-work.md#worktoml-in-full).

### `worker-idle.toml`

- **Where:** `~/.config/slimemold/worker-idle.toml` (or `rules/worker-idle.toml`).
- **Who may write:** you (or `sync --rules-commit`).
- **Symlink / `rules/`:** accepts symlinks (max 4 KiB); allowed in `rules/`.
- **Without it:** idle-spore and silent-spore notices are off.
- **Unknown key:** refused.

| Key | Needed | Default | Rule |
| --- | --- | --- | --- |
| `idle_minutes` | no | `15` | Integer `>= 1`; minutes before sending `worker-idle`. |
| `silent_minutes` | no | `60` | Integer `>= 1`; minutes before waking/reporting a silent spore or agent. |

An empty file enables both with their defaults. See
[Spores and levels](spores-and-levels.md#idle-and-silent-spore-notices).

## Companion configuration

The deploy watchdog reads its own TOML file (`watchdog.toml`), separate from Slime Mold. See
[`watchdog/README.md`](../../watchdog/README.md).
