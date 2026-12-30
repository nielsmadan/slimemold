# Built-in clock service (`slimemold clock`)

`slimemold clock` replaces external shell wrappers and separate LaunchAgents with one supervised launchd service. It loads [the clock service file](clock-service.example.toml), runs each workload in an independent lane, injects only the named secrets each job asks for, drains cleanly across version upgrades, and reports live state to `slimemold clock status`, `slimemold health`, and `slimemold selfcheck`.

## What it supervises

`slimemold clock run` runs a single-threaded `selectors` loop with four built-in lanes, an optional fifth (`models`), plus any configured `[[timed_jobs]]`:

1. **`tick` + `nudge`** (`jobs.tick`, `jobs.nudge`): runs `tick --as-clock --apply` then `nudge --as-clock --apply` sequentially in one lane. `tick` is the primary step, so a `nudge` failure does not hide `tick`'s exit status. It also wakes immediately when the pause marker changes.
2. **`poll`** (`jobs.poll`): runs `poll --as-clock --apply` when `~/.config/slimemold/poll.toml` exists (skipped otherwise). Before starting, it waits up to `wait_for_tick_secs` (default `300`) while `tick` is due or active, then proceeds anyway (`poll-wait-expired`). A slow or hanging `poll` never delays `tick`, and a long `tick` only defers `poll` up to that cap.
3. **`resources`** (`jobs.resources`): runs `resources sample` independently (default every `60` seconds, `45` second timeout) at `nice = 5` and `low_priority_io = true` (`setiopolicy_np` `IOPOL_THROTTLE` on macOS).
4. **`waiting`** (`jobs.waiting`): keeps `waiting serve --as-clock` running continuously when `enabled = true`, restarting with bounded exponential backoff (`1s` to `30s`, reset after `30s` stable). `slimemold waiting refresh` is answered within seconds even while `poll` is hanging or `tick` is busy.
5. **`models`** (`jobs.models`, optional): runs `models refresh --scheduled` to update the scores that `slimemold models` shows. The lane exists only when the file has a `[jobs.models]` table that names `ARTIFICIAL_ANALYSIS_KEY` (normally in `optional_secrets`). See [Model scores](#model-scores).
6. **Extra timed jobs** (`[[timed_jobs]]`): each entry runs in its own independent lane with its own `interval_secs`, `timeout_secs`, optional fixed non-secret `env` values (such as `SSH_CONNECTION` or a custom `PATH`), `when_exists`, `nice`, `low_priority_io`, and narrow `required_secrets`/`optional_secrets`. By default its output is discarded (`DEVNULL`, not stored on disk) while its exit code and `last_duration_secs` are recorded in `slimemold clock status` (set `log_file` explicitly to capture output).

### Model scores

```toml
[jobs.models]
interval_secs = 86400  # default
timeout_secs = 120     # default
optional_secrets = ["ARTIFICIAL_ANALYSIS_KEY"]
```

- **When it runs:** when the last good fetch is at least `interval_secs` old, or there was none. A restart of the clock does not cause a fetch. After any attempt it waits two hours (or `interval_secs`, if shorter) before the next one, also across a restart. The last good fetch is `fetched_at` in `models.json`; the last attempt is the modification time of `models.lock`. A refresh by hand counts too.
- **Limit of the source:** 100 requests in 24 hours, about five for each fetch. With the two-hour wait, a day of failing fetches stays at about 60. Keep `interval_secs` at two hours or more.
- **A failed fetch** keeps the earlier values and stores the reason as `problem`, which `slimemold models` shows. The job still counts as `ok`. It fails only when it cannot record the result (for example an unreadable `models.json`), or when the injector or the time limit stops it.
- **The key is missing from the store:** with the key in `optional_secrets`, the job starts every two hours, finds no key and ends as `ok`, without a log line. It fetches within two hours after the key is added. In `required_secrets`, a missing key is a failed run, as for every job.
- **Paused:** with `--as-clock` it does not run while the installation is paused.
- **An existing `[[timed_jobs]]` entry for `models refresh`** keeps working. Remove it when you add this table, otherwise both fetch. An entry that is itself named `models` cannot stand beside the table.

### Narrow per-job secret isolation

Secrets never enter the supervisor's own environment, logs, state file, or unrelated jobs:

- Jobs with empty `required_secrets` and `optional_secrets` (such as `tick`, `nudge`, and `resources`) run without calling `[injector]`, receiving only `HOME`, `PATH`, `LANG`, and optional `SLIMEMOLD_ALERT_COMMAND` (plus caller XDG/TMPDIR vars when run interactively without `--as-clock`).
- The supervisor starts every job with umask `077`. Processes that the job starts itself inherit it unless they change it; one started by a separate server that already runs, such as tmux, has that server's umask.
- Jobs that declare secrets run through an isolated child trampoline (`python -I -B -m slimemold.commands.clock_exec`): `[injector].command` runs with its stdout and stderr redirected to `/dev/null` so injector output never enters any log; the supervisor passes a fixed status pipe and, when the job captures logs, a log pipe to `clock_exec` as extra descriptors, which `clock_exec` checks first (the status pipe must always be an open pipe, and the log pipe when the job has one) and then binds to stdout/stderr right before `os.execve` after re-verifying `clock-service.toml` trust, config SHA-256 digest, target argument digest, and `store_variable`, extracting **only** that job's `required_secrets` and `optional_secrets`, and stripping everything else (including `[injector.env]` and unrelated tokens).
- **Injector descriptor rule:** `[injector].command` must pass on **every** inherited file descriptor to the command it launches — including the lane's lock descriptor, not only the two pipes — as shell `exec` and Go wrappers such as `sops exec-env` do (forwarding only the pipes would pass the pipe check while silently dropping the lane lock, letting a job run twice after a supervisor crash). In a Python injector, use `os.execvpe`/`os.execve` or pass `close_fds=False` to `subprocess.run()`; if the injector closes inherited pipes, `clock_exec` exits immediately with code `107` without running the job, and the supervisor logs `job-injector-failed` with `"reason": "descriptors-closed"`. If the injector closes descriptors and also replaces code `107` before the handover, it shows up as `job-injector-failed` without a reason; once the target has started, a replaced exit code only changes the job's own recorded exit and is not an injector failure.
- A missing required secret or an injector failure fails only that job and records a fixed event (`job-missing-secrets` naming only the missing variable names, `job-injector-failed`, or `job-exec-failed`) with the exit status, leaving all other lanes healthy.
- A job that receives keys could print them itself; the supervisor does not filter a job's own output.

## Trust and ownership rules

In `--as-clock` mode, `slimemold clock run` enforces the same installation boundary as `/etc/slimemold/clock.toml`:

- `clock-service.toml` (default `/etc/slimemold/clock-service.toml`) must itself be a regular file (never a symlink) with one hard link and size at most 64 KiB, owned by `root` or the protected installation owner, **never** owned or writable by the service account, group, or others.
- The discovered LaunchAgent plist may be a symlink in `~/Library/LaunchAgents` pointing to a regular file (at most 64 KiB) in a protected directory, or a regular file in `/Library/LaunchAgents`; its resolved target file must be owned by `root` or the protected installation owner, never owned or writable by the service account, group, or others.
- Every parent directory of `clock-service.toml` and of the resolved plist target must satisfy the same ownership and write protection (`0o022` clear). A user-writable source checkout does not grant ownership: only `root` or a protected installation owner qualifies.
- Executables named in `[injector].command` or in a job's `argv` are **not** refused if writable by the service account: because the service account runs the injector itself, refusing them would add no security boundary and would block legitimate local tools. Instead, `slimemold clock plist` warns on stderr for each literal absolute path in `[injector].command`, `program` (when built-in jobs take secrets), or a secret-bearing job's `argv` whose file or parent directory is writable by the service account. No warning from `clock plist` is **not** a pass: check the whole chain by hand — the injector, every helper and interpreter that it and the jobs find through `PATH`, and the `PATH` the jobs actually receive.
- Edits to `clock-service.toml` are picked up automatically: when its content changes and the new file is valid and trusted, the supervisor drains cleanly with reason `config-change` and exits `0` so `launchd` restarts it with the new settings (no manual restart needed). If the edited file is invalid or untrusted, the supervisor keeps running with its loaded config, logs `supervisor-config-error`, and reports `config_error` in `slimemold clock status` and `slimemold health`. Changes to the three plist-baked settings (`log_dir`, `drain_limit_secs`, `session_type`) still require regenerating the plist with `slimemold clock plist` and reloading it (`launchctl bootout` then `launchctl bootstrap`); when only those settings change, the supervisor logs `supervisor-config-plist-reload-needed` and keeps running until the plist is reloaded.
- Interactive runs (without `--as-clock`) allow a user-owned config file (`~/.config/slimemold/clock-service.toml`) and accept `--state-dir`, `--entrypoint`, `--pause-marker`, and `--no-conflict-check` for local testing.

### Plist generation (`slimemold clock plist`)

`slimemold clock plist` renders or atomically writes (mode `0644`, refusing symlinks) a `launchd` plist with `RunAtLoad = true`, `KeepAlive = true`, `ThrottleInterval = 5`, `LimitLoadToSessionType = "Background"` (configurable via `session_type` in `clock-service.toml`), `ProcessType = Interactive`, `ExitTimeOut = drain_limit_secs + 30`, `StandardOutPath` / `StandardErrorPath` set to `<log_dir>/supervisor.log`, and `EnvironmentVariables` (`PATH`, `LANG`, optional `SLIMEMOLD_ALERT_COMMAND`):

- Pass `--label` ending in `.slimemold-clock` or `.slimemold-tick`.
- When running `clock plist` as `root`, pass `--home /path/to/service-home` whenever `log_dir` uses the default or `~/...` (otherwise `~` would resolve to root's home).
- If you run `clock plist --out ...` as a non-root user and the written file is writable by you, it warns on stderr that `--as-clock` requires the plist and `clock-service.toml` to be owned by `root` or the protected installation owner.
- When writing `--out` inside a scanned `LaunchAgents` folder (`~/Library/LaunchAgents` or `/Library/LaunchAgents`), `clock plist` refuses if another `*.slimemold-tick.plist` or `*.slimemold-clock.plist` already exists there under a different name. Prepare replacement plists outside those folders first.

### LaunchAgent discovery

`clock_install.discover()` scans `~/Library/LaunchAgents` and `/Library/LaunchAgents` for `*.slimemold-tick.plist` and `*.slimemold-clock.plist`. It recognizes both supervised (`slimemold clock run`) plists and legacy (`slimemold-clock` wrapper) plists. Finding more than one distinct target plist fails discovery across `selfcheck`, `cycle`, and `health` rather than guessing which one counts.

## Install from scratch

### System-owned config and plist (recommended)

1. Ensure `/etc/slimemold/clock.toml` exists with `clock_recipients` (and optional `pause_marker`), owned by `root` and mode `0644`.
2. Copy [`docs/clock-service.example.toml`](clock-service.example.toml) to `/etc/slimemold/clock-service.toml`, set `path`, `log_dir`, `[injector]`, and job settings, and verify root ownership (`chmod 644 /etc/slimemold/clock-service.toml` in a root-owned `0755` `/etc/slimemold`).
3. Write the LaunchAgent plist as root (setting `--home` to the service user's home):

```sh
sudo slimemold clock plist \
  --label org.example.slimemold-clock \
  --home /Users/example \
  --program /opt/example/slimemold/current/bin/slimemold \
  --out /Library/LaunchAgents/org.example.slimemold-clock.plist
```

4. Bootstrap the LaunchAgent as the service user:

```sh
launchctl bootstrap gui/$(id -u) /Library/LaunchAgents/org.example.slimemold-clock.plist
```

### Protected installation-owner checkout (symlinked into `~/Library/LaunchAgents`)

When Slime Mold is installed under a separate installation owner (not the service account):

1. Keep `clock-service.toml` (for example `/etc/slimemold/clock-service.toml` or another path owned by root/installation owner) and the generated plist in directories protected from writes by the service account.
2. Render the plist into that protected directory as the installation owner or root:

```sh
slimemold clock plist \
  --label org.example.slimemold-clock \
  --config /etc/slimemold/clock-service.toml \
  --home /Users/example \
  --program /opt/example/slimemold/current/bin/slimemold \
  --out /opt/example/launchd/org.example.slimemold-clock.plist
```

3. Symlink it into the service user's `LaunchAgents` folder and bootstrap it (`write_plist` refuses to overwrite symlinks, so update the target file rather than passing `--out` to the symlink path):

```sh
ln -s /opt/example/launchd/org.example.slimemold-clock.plist ~/Library/LaunchAgents/org.example.slimemold-clock.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/org.example.slimemold-clock.plist
```

## Switch over from existing LaunchAgents

Unloading the old LaunchAgents **before** loading the new one is what prevents two schedulers from overlapping. As a safety net (not mutual exclusion), `slimemold clock run` asks `launchctl list` for loaded labels at startup (failing closed) and again roughly once a minute in the background:

- Every loaded `*.slimemold-tick` and `*.slimemold-clock` label other than `--label` counts as a conflict, even if its plist file was already removed.
- Every label listed in top-level `replaces = [...]` (for example `["org.example.resources"]`) counts as a conflict while loaded. For any label outside `*.slimemold-tick`, `*.slimemold-clock`, and `replaces`, Slime Mold cannot know it exists.
- If `--label` itself is loaded running something other than `slimemold clock run`, it counts as a conflict.
- If a conflict appears while the service is running, it is noticed within about one minute, logged once (`supervisor-conflict`), shown in `clock status` (`conflict_error`), and fails `health`; new work is blocked in every lane (including `resources` and `waiting`), running timed work drains cleanly, `waiting` stops, and the service resumes automatically once the conflicting agent is unloaded. An unreadable `launchctl` response while running is ignored rather than wedging the service.

You can either keep the existing `*.slimemold-tick` label in place (minimizing external config/watchdog changes) or move to `*.slimemold-clock`:

1. Create and check `/etc/slimemold/clock-service.toml` (protected from service-account writes), listing any standalone LaunchAgents it replaces under `replaces = [...]`.
2. **Audit the whole execution chain by hand:** check who can write the injector, every helper and interpreter that the injector and the jobs find through `PATH`, and every directory in the `PATH` the jobs actually receive (including any per-job `[timed_jobs.env]` `PATH`). Run `slimemold clock plist` to render the replacement plist **outside** `~/Library/LaunchAgents` and `/Library/LaunchAgents` and review any stderr warnings about writable paths — keeping in mind that no warning is **not** a pass.
3. Unload the legacy LaunchAgents the supervisor replaces **first**, before removing or swapping any plist files (old `.slimemold-tick` wrapper, any standalone `resources` sampler agent, and any standalone `waiting serve` agent):

```sh
launchctl bootout gui/$(id -u)/org.example.slimemold-tick
launchctl bootout gui/$(id -u)/org.example.resources
launchctl bootout gui/$(id -u)/org.example.waiting-serve
```

4. Remove the old plist files (if switching labels, ensure only one matching `.slimemold-tick` or `.slimemold-clock` plist will remain in `~/Library/LaunchAgents` and `/Library/LaunchAgents`), move or link the prepared supervised plist into place, and bootstrap it:

```sh
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/org.example.slimemold-clock.plist
```

5. Check status, self-check, and health (below). Later edits to `clock-service.toml` are picked up automatically once valid and trusted; changes to `log_dir`, `drain_limit_secs`, or `session_type` still require regenerating the plist with `slimemold clock plist` and reloading it.

### Upgrading from an earlier supervised build

If you are already running the built-in clock service from an earlier build:

1. **No plist regeneration is required** unless you are also changing `log_dir`, `drain_limit_secs`, or `session_type`. When the installed `slimemold` binary changes, the running supervisor drains cleanly and `launchd` starts the new build automatically.
2. **Audit the whole execution chain by hand:** check who can write the injector, every helper and interpreter that the injector and the jobs find through `PATH`, and every directory in the `PATH` the jobs actually receive. You can also run `slimemold clock plist --label <your-label> --home <service-home>` (without `--out`) to see stderr warnings for literal absolute paths in `[injector].command`, `program`, or secret-bearing `[[timed_jobs]].argv`, but no warning is **not** a pass.
3. **Remove any extra matching plists:** make sure only one `*.slimemold-tick.plist` or `*.slimemold-clock.plist` exists across `~/Library/LaunchAgents` and `/Library/LaunchAgents` (even an unloaded second plist now fails `health` as well as `selfcheck` and `cycle`).
4. **Optional `replaces = [...]`:** if you still have or want guardrails against standalone LaunchAgents whose labels do not end in `.slimemold-tick` or `.slimemold-clock`, list them under top-level `replaces = [...]` in `clock-service.toml`; the supervisor picks up the edit automatically.

## Inspect

- **Live supervisor state:** `slimemold clock status --json` (accepts `--state-dir`) probes `clock-supervisor.lock` and reads `clock-supervisor.json`, reporting `running`, `pid`, `started_at`, `updated_at`, `active` children, `held_lanes` (lanes waiting on an inherited per-lane lock), per-lane/step `jobs` snapshots (`running`, `pid`, `last_started_at`, `last_finished_at`, `last_duration_secs`, `last_exit`, `last_status`, `restarts`), `startup_error`, `config_error`, and `conflict_error`.
- **Health contract:** `slimemold health --json` includes the additive `supervisor` object (while keeping `schema_version = 1`), sets `launchd_last_exit` to `null` for supervised `clock-tick` (since launchd monitors the long-running supervisor), fails when multiple matching clock plists are installed or when a runtime `conflict_error` is active, surfaces `startup_error`, `config_error`, and `held_lanes` in `warnings`, and surfaces supervisor-observed non-zero exits (such as timeouts or crashes before SQLite opens) in `failed_runs`. See [the health contract](health-contract.md).
- **Self-check:** `slimemold selfcheck --json` validates the protected `clock-service.toml` under `config_parses` when a supervised LaunchAgent is discovered, and verifies `jobs_loaded`.
- **launchd status:** `launchctl print gui/$(id -u)/<label>` shows launchd state, PID, `ProgramArguments`, and `ExitTimeOut`.
- **Logs:** `<log_dir>` (default `~/Library/Logs/slimemold`, directory mode `0700`, files mode `0600`, symlinks refused, rotated at 1 MiB keeping 3 backups `.1`, `.2`, `.3`):
  - `tick.log`: supervisor lifecycle events (`supervisor-started`, `supervisor-drain`, `supervisor-pause-change`, `supervisor-config-error`, `supervisor-config-recovered`, `supervisor-config-plist-reload-needed`, `supervisor-conflict`, `supervisor-conflict-cleared`, `supervisor-lane-busy`, `supervisor-lane-cleared`, `supervisor-stopped`, `supervisor-start-error`, `job-missing-secrets`, `job-injector-failed`, `job-exec-failed`, `job-other-groups-left`), `tick`, `nudge`, `poll`, and any `[[timed_jobs]]` that explicitly set `log_file = "tick.log"`.
  - `resources.log`: `resources sample` output.
  - `waiting.log`: `waiting serve` output.
  - `models.log`: `models refresh` output.
  - `supervisor.log`: launchd `StandardOutPath`/`StandardErrorPath` for early startup errors before the rotating log opens.

## Upgrades, pauses, and stopping

- **Version upgrades and config reloads:** the supervisor checks the `slimemold` executable, `clock-service.toml` (including parent directory trust), and the pause marker once per second at rest. When an install updates the executable, or when `clock-service.toml` changes to a valid, trusted config with runtime changes, the supervisor enters `upgrade` or `config-change` drain: it stops scheduling new runs (and will not start `nudge` after a finishing `tick`), cancels the always-on `waiting` lane immediately, lets every currently running timed step (`tick`, `nudge`, `poll`, `resources`, `models`, and extra timed jobs) finish within its own timeout under the shared `drain_limit_secs`, records each finished step, and exits `0`. `launchd` (`KeepAlive = true`, `ThrottleInterval = 5`) starts the new build or config automatically.
- **Pause-marker changes:** the supervisor watches `pause_marker` from `/etc/slimemold/clock.toml`. Any appearance, disappearance, or change logs `supervisor-pause-change` and triggers the `tick` lane immediately so pause/shutdown requests and post-resume ticks run without waiting for the next 5-minute boundary.
- **Stopping (`launchctl bootout` / `SIGTERM`):** the supervisor enters `signal` drain with the same rule — stopping `waiting` immediately, starting nothing new, and letting any currently running timed step finish within its own timeout under `drain_limit_secs` (matching launchd's `ExitTimeOut = drain_limit_secs + 30`), so neither `bootout` nor shutdown cuts off an in-flight `tick`, `nudge`, or `poll` while idle shutdowns still exit immediately. Remaining or timed-out children are ended by signalling only the still-unreaped child's own process group (`SIGTERM` then `SIGKILL` after `5s`), never signalling after reap and leaving any other process groups alone (reported via `job-other-groups-left`).
- **Crash recovery (`SIGKILL`) without PID-record signalling:** the supervisor never signals processes based on `clock-supervisor.json`. Instead, before spawning any child it takes a per-lane exclusive `flock` (`clock-lane-<lane>.lock` in the state directory) and hands the open descriptor to the child (`pass_fds`), which holds it until exit (Slime Mold's own subprocesses close extra descriptors by default, so spawned sessions never inherit it). `waiting serve` started by the supervisor runs with `--exit-with-parent`, noticing a lost parent even during a running collection and ending both its collection and itself. If a new supervisor starts after a crash while a previous timed step is still finishing, that lane's lock cannot be acquired: the new supervisor leaves it alone, logs `supervisor-lane-busy` once, reports it in `held_lanes` (`clock status` and `health`), runs every other lane normally, and starts the held lane automatically once the previous process exits and releases its lock.

## Roll back

### To an earlier supervised build

If the older build already includes `slimemold clock run`:

1. If you added `replaces = [...]` to `clock-service.toml`, remove it first (older supervised builds reject unknown top-level keys).
2. If you added `[jobs.models]`, remove that table first too (builds without this job reject unknown tables under `[jobs]`). They read the existing `models.json` as it is.
3. Switch `current` back to the older build. The running supervisor notices the executable change, drains cleanly, and `launchd` starts the older build automatically.

### To a pre-supervisor build

Always unload the supervised LaunchAgent and restore the legacy plists **before** switching `current` back to a build without `slimemold clock run` (otherwise `KeepAlive` would fail in a loop if left loaded):

1. Unload the supervised LaunchAgent:

```sh
launchctl bootout gui/$(id -u)/<label>
```

2. Remove the supervised plist (if it uses `.slimemold-clock`, so `clock_install.discover()` sees only one plist) and restore the legacy `.slimemold-tick` plist (pointing at `slimemold-clock`) plus any legacy `resources` / `waiting serve` plists.
3. Switch `current` back to the older Slime Mold build.
4. Bootstrap the restored legacy LaunchAgents with `launchctl bootstrap`.

Compatibility notes:

- `launcher.toml`, `config.toml`, `/etc/slimemold/clock.toml`, `history.sqlite3`, and `scheduler` journal files keep their exact formats, so older builds read them directly.
- `clock-supervisor.json` keeps `schema_version = 1`; earlier supervised builds ignore the additive `conflict_error` and `held_lanes` fields as well as `clock-lane-*.lock` files, and pre-supervisor builds ignore `clock-supervisor.json`, `clock-supervisor.lock`, `clock-lane-*.lock`, and `clock-service.toml`.

## Architecture and invariants

- **Acyclic layout:** `runtime/log_rotate.py` (rotating log writer) and `runtime/process_group.py` (executable identity, unreaped child-group signalling, macOS `setpriority`/`setiopolicy_np`) have zero internal dependencies -> `scheduler/supervisor_state.py` (supervisor & per-lane `flock` locks, atomic `0o600` state) and `scheduler/supervisor.py` (`selectors` multi-lane engine + background conflict poll) -> `config/clock_service.py` & `config/clock_install.py` -> `diagnostics/{health,selfcheck}.py` -> `commands/clock_exec.py` & `commands/clock_service.py`.
- **Zero injector key leakage:** `[injector]` runs with stdout/stderr routed to `/dev/null`; `clock_exec` verifies config/args SHA-256 digests, scrubs unrelated variables, binds the job's log pipe to stdout/stderr right before `os.execve`, and reports missing keys or setup errors over a fixed status pipe. A job that receives keys could still print them itself.
- **Watchdog compatibility:** `schema_version = 1` on `health` and `selfcheck` is preserved; `supervisor` is additive, and `launchd_last_exit` is `null` when supervised.
