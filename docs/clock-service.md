# Built-in clock service (`slimemold clock`)

`slimemold clock` replaces external shell wrappers and separate LaunchAgents with one supervised launchd service. It loads [the clock service file](clock-service.example.toml), runs each workload in an independent lane, injects only the named secrets each job asks for, drains cleanly across version upgrades, and reports live state to `slimemold clock status`, `slimemold health`, and `slimemold selfcheck`.

## What it supervises

`slimemold clock run` runs a single-threaded `selectors` loop with four built-in lanes plus any configured `[[timed_jobs]]`:

1. **`tick` + `nudge`** (`jobs.tick`, `jobs.nudge`): runs `tick --as-clock --apply` then `nudge --as-clock --apply` sequentially in one lane. `tick` is the primary step, so a `nudge` failure does not hide `tick`'s exit status. It also wakes immediately when the pause marker changes.
2. **`poll`** (`jobs.poll`): runs `poll --as-clock --apply` when `~/.config/slimemold/poll.toml` exists (skipped otherwise). Before starting, it waits up to `wait_for_tick_secs` (default `300`) while `tick` is due or active, then proceeds anyway (`poll-wait-expired`). A slow or hanging `poll` never delays `tick`, and a long `tick` only defers `poll` up to that cap.
3. **`resources`** (`jobs.resources`): runs `resources sample` independently (default every `60` seconds, `45` second timeout) at `nice = 5` and `low_priority_io = true` (`setiopolicy_np` `IOPOL_THROTTLE` on macOS).
4. **`waiting`** (`jobs.waiting`): keeps `waiting serve --as-clock` running continuously when `enabled = true`, restarting with bounded exponential backoff (`1s` to `30s`, reset after `30s` stable). `slimemold waiting refresh` is answered within seconds even while `poll` is hanging or `tick` is busy.
5. **Extra timed jobs** (`[[timed_jobs]]`): each entry runs in its own independent lane with its own `interval_secs`, `timeout_secs`, optional fixed non-secret `env` values (such as `SSH_CONNECTION` or a custom `PATH`), `when_exists`, `nice`, `low_priority_io`, and narrow `required_secrets`/`optional_secrets`. By default its output is discarded (`DEVNULL`, not stored on disk) while its exit code and `last_duration_secs` are recorded in `slimemold clock status` (set `log_file` explicitly to capture output).

### Narrow per-job secret isolation

Secrets never enter the supervisor's own environment, logs, state file, or unrelated jobs:

- Jobs with empty `required_secrets` and `optional_secrets` (such as `tick`, `nudge`, and `resources`) run without calling `[injector]`, receiving only `HOME`, `PATH`, `LANG`, and optional `SLIMEMOLD_ALERT_COMMAND` (plus caller XDG/TMPDIR vars when run interactively without `--as-clock`).
- Jobs that declare secrets run through an isolated child trampoline (`python -I -B -m slimemold.commands.clock_exec`): `[injector].command` runs first, then `clock_exec` re-verifies `clock-service.toml` trust, config SHA-256 digest, target argument digest, and `store_variable`, extracts **only** that job's `required_secrets` and `optional_secrets`, strips everything else (including `[injector.env]` and unrelated tokens), and `os.execve`s the target.
- A missing required secret fails only that job (naming the missing variable names on stderr, never values), leaving all other lanes healthy.

## Trust and ownership rules

In `--as-clock` mode, `slimemold clock run` enforces the same installation boundary as `/etc/slimemold/clock.toml`:

- `clock-service.toml` (default `/etc/slimemold/clock-service.toml`) must itself be a regular file (never a symlink) with one hard link and size at most 64 KiB, owned by `root` or the protected installation owner, **never** owned or writable by the service account, group, or others.
- The discovered LaunchAgent plist may be a symlink in `~/Library/LaunchAgents` pointing to a regular file (at most 64 KiB) in a protected directory, or a regular file in `/Library/LaunchAgents`; its resolved target file must be owned by `root` or the protected installation owner, never owned or writable by the service account, group, or others.
- Every parent directory of `clock-service.toml` and of the resolved plist target must satisfy the same ownership and write protection (`0o022` clear). A user-writable source checkout does not grant ownership: only `root` or a protected installation owner qualifies.
- Edits to `clock-service.toml` are picked up automatically: when its content changes and the new file is valid and trusted, the supervisor drains cleanly with reason `config-change` and exits `0` so `launchd` restarts it with the new settings (no manual restart needed). If the edited file is invalid or untrusted, the supervisor keeps running with its loaded config, logs `supervisor-config-error`, and reports `config_error` in `slimemold clock status` and `slimemold health`. Changes to the three plist-baked settings (`log_dir`, `drain_limit_secs`, `session_type`) still require regenerating the plist with `slimemold clock plist` and reloading it (`launchctl bootout` then `launchctl bootstrap`); when only those settings change, the supervisor logs `supervisor-config-plist-reload-needed` and keeps running until the plist is reloaded.
- Interactive runs (without `--as-clock`) allow a user-owned config file (`~/.config/slimemold/clock-service.toml`) and accept `--state-dir`, `--entrypoint`, `--pause-marker`, and `--no-conflict-check` for local testing.

### Plist generation (`slimemold clock plist`)

`slimemold clock plist` renders or atomically writes (mode `0644`, refusing symlinks) a `launchd` plist with `RunAtLoad = true`, `KeepAlive = true`, `ThrottleInterval = 5`, `LimitLoadToSessionType = "Background"` (configurable via `session_type` in `clock-service.toml`), `ProcessType = Interactive`, `ExitTimeOut = drain_limit_secs + 30`, `StandardOutPath` / `StandardErrorPath` set to `<log_dir>/supervisor.log`, and `EnvironmentVariables` (`PATH`, `LANG`, optional `SLIMEMOLD_ALERT_COMMAND`):

- Pass `--label` ending in `.slimemold-clock` or `.slimemold-tick`.
- When running `clock plist` as `root`, pass `--home /path/to/service-home` whenever `log_dir` uses the default or `~/...` (otherwise `~` would resolve to root's home).
- If you run `clock plist --out ...` as a non-root user and the written file is writable by you, it warns on stderr that `--as-clock` requires the plist and `clock-service.toml` to be owned by `root` or the protected installation owner.

### LaunchAgent discovery

`clock_install.discover()` scans `~/Library/LaunchAgents` and `/Library/LaunchAgents` for `*.slimemold-tick.plist` and `*.slimemold-clock.plist`. It recognizes both supervised (`slimemold clock run`) plists and legacy (`slimemold-clock` wrapper) plists. Finding more than one distinct target plist fails discovery rather than guessing.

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

`slimemold clock run` checks all installed `*.slimemold-tick.plist` and `*.slimemold-clock.plist` candidates plus `--label` and refuses to start if any other candidate is loaded in `gui/$(id -u)`, or if `--label` is loaded running something other than `slimemold clock run`.

You can either keep the existing `*.slimemold-tick` label in place (minimizing external config/watchdog changes) or move to `*.slimemold-clock`:

1. Create and check `/etc/slimemold/clock-service.toml` (protected from service-account writes).
2. Unload the legacy LaunchAgents the supervisor replaces **first**, before removing or swapping any plist files (old `.slimemold-tick` wrapper, any standalone `resources` sampler agent, and any standalone `waiting serve` agent):

```sh
launchctl bootout gui/$(id -u)/org.example.slimemold-tick
launchctl bootout gui/$(id -u)/org.example.resources
launchctl bootout gui/$(id -u)/org.example.waiting-serve
```

3. Remove the old plist files (if switching labels, ensure only one matching `.slimemold-tick` or `.slimemold-clock` plist will remain in `~/Library/LaunchAgents` and `/Library/LaunchAgents`), generate the supervised plist for your chosen label (`org.example.slimemold-tick` or `org.example.slimemold-clock`), install or link it, and bootstrap it:

```sh
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/org.example.slimemold-clock.plist
```

4. Check status, self-check, and health (below). Later edits to `clock-service.toml` are picked up automatically once valid and trusted; changes to `log_dir`, `drain_limit_secs`, or `session_type` still require regenerating the plist with `slimemold clock plist` and reloading it.

## Inspect

- **Live supervisor state:** `slimemold clock status --json` (accepts `--state-dir`) probes `clock-supervisor.lock` and reads `clock-supervisor.json`, reporting `running`, `pid`, `started_at`, `updated_at`, `active` children, per-lane/step `jobs` snapshots (`running`, `pid`, `last_started_at`, `last_finished_at`, `last_duration_secs`, `last_exit`, `last_status`, `restarts`), `startup_error`, and `config_error`.
- **Health contract:** `slimemold health --json` includes the additive `supervisor` object (while keeping `schema_version = 1`), sets `launchd_last_exit` to `null` for supervised `clock-tick` (since launchd monitors the long-running supervisor), surfaces active startup failures in `warnings` and `clock-tick`, and surfaces supervisor-observed non-zero exits (such as timeouts or crashes before SQLite opens) in `failed_runs`. See [the health contract](health-contract.md).
- **Self-check:** `slimemold selfcheck --json` validates the protected `clock-service.toml` under `config_parses` when a supervised LaunchAgent is discovered, and verifies `jobs_loaded`.
- **launchd status:** `launchctl print gui/$(id -u)/<label>` shows launchd state, PID, `ProgramArguments`, and `ExitTimeOut`.
- **Logs:** `<log_dir>` (default `~/Library/Logs/slimemold`, directory mode `0700`, files mode `0600`, symlinks refused, rotated at 1 MiB keeping 3 backups `.1`, `.2`, `.3`):
  - `tick.log`: supervisor lifecycle events (`supervisor-started`, `supervisor-drain`, `supervisor-pause-change`, `supervisor-config-error`, `supervisor-config-recovered`, `supervisor-config-plist-reload-needed`, `supervisor-stopped`, `supervisor-start-error`, `supervisor-conflict`, `supervisor-orphan-*`), `tick`, `nudge`, `poll`, and any `[[timed_jobs]]` that explicitly set `log_file = "tick.log"`.
  - `resources.log`: `resources sample` output.
  - `waiting.log`: `waiting serve` output.
  - `supervisor.log`: launchd `StandardOutPath`/`StandardErrorPath` for early startup errors before the rotating log opens.

## Upgrades, pauses, and stopping

- **Version upgrades and config reloads:** the supervisor checks the `slimemold` executable, `clock-service.toml` (including parent directory trust), and the pause marker once per second at rest. When an install updates the executable, or when `clock-service.toml` changes to a valid, trusted config with runtime changes, the supervisor enters `upgrade` or `config-change` drain: it stops scheduling new runs (and will not start `nudge` after a finishing `tick`), cancels the always-on `waiting` lane immediately, lets every currently running timed step (`tick`, `nudge`, `poll`, `resources`, and extra timed jobs) finish within its own timeout under the shared `drain_limit_secs`, records each finished step, and exits `0`. `launchd` (`KeepAlive = true`, `ThrottleInterval = 5`) starts the new build or config automatically.
- **Pause-marker changes:** the supervisor watches `pause_marker` from `/etc/slimemold/clock.toml`. Any appearance, disappearance, or change logs `supervisor-pause-change` and triggers the `tick` lane immediately so pause/shutdown requests and post-resume ticks run without waiting for the next 5-minute boundary.
- **Stopping (`launchctl bootout` / `SIGTERM`):** the supervisor enters `signal` drain with the same rule — stopping `waiting` immediately, starting nothing new, and letting any currently running timed step finish within its own timeout under `drain_limit_secs` (matching launchd's `ExitTimeOut = drain_limit_secs + 30`), so neither `bootout` nor shutdown cuts off an in-flight `tick`, `nudge`, or `poll` while idle shutdowns still exit immediately. Remaining or timed-out children are ended via two-phase process-group termination (`SIGTERM` then `SIGKILL` after `5s`), reaped, and the supervisor exits `0`.
- **Detached session safety:** process-group cancellation runs with `same_session_only=True`, so agent sessions started in separate Bellhop/tmux sessions are never signalled when a `tick` times out or the supervisor stops.
- **`SIGKILL` orphan cleanup:** every spawned child is written immediately to `clock-supervisor.json` with `(pid, pgid, started_at, process_start)`. On restart after an unclean kill, the next supervisor acquires `clock-supervisor.lock`, verifies surviving `(pid, pgid, process_start)` entries against the live process table (`same_session_only=True`), and terminates verified orphans before starting any lane.

## Roll back

Always unload the supervised LaunchAgent and restore the legacy plists **before** switching `current` back to an older build (an older build has no `slimemold clock run` subcommand, so `KeepAlive` would fail in a loop if left loaded):

1. Unload the supervised LaunchAgent:

```sh
launchctl bootout gui/$(id -u)/<label>
```

2. Remove the supervised plist (if it uses `.slimemold-clock`, so `clock_install.discover()` sees only one plist) and restore the legacy `.slimemold-tick` plist (pointing at `slimemold-clock`) plus any legacy `resources` / `waiting serve` plists.
3. Switch `current` back to the older Slime Mold build.
4. Bootstrap the restored legacy LaunchAgents with `launchctl bootstrap`.

Compatibility notes:

- `launcher.toml`, `config.toml`, `/etc/slimemold/clock.toml`, `history.sqlite3`, and `scheduler` journal files keep their exact formats, so older builds read them directly.
- Older builds ignore leftover `clock-supervisor.json`, `clock-supervisor.lock`, and `clock-service.toml`.

## Architecture and invariants

- **Acyclic layout:** `runtime/log_rotate.py` (rotating log writer) and `runtime/process_group.py` (executable identity, two-phase same-session process-group cancel, macOS `setpriority`/`setiopolicy_np`) have zero internal dependencies -> `scheduler/supervisor_state.py` (lock, atomic `0o600` state, verified orphan cleanup) and `scheduler/supervisor.py` (`selectors` multi-lane engine) -> `config/clock_service.py` & `config/clock_install.py` -> `diagnostics/{health,selfcheck}.py` -> `commands/clock_exec.py` & `commands/clock_service.py`.
- **Zero key leakage:** `[injector]` variables and secrets are injected only into the short-lived `clock_exec` child for the specific job that requested them, verified against config/args SHA-256 digests, and scrubbed before `os.execve`.
- **Watchdog compatibility:** `schema_version = 1` on `health` and `selfcheck` is preserved; `supervisor` is additive, and `launchd_last_exit` is `null` when supervised.
