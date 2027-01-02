# Clock service internals (`slimemold clock`)

This page is for contributors working on `slimemold clock` and authors of secret injectors called by the supervisor. Every key of `clock-service.toml` is explained in [Configuration files](user/configuration-files.md#clock-servicetoml) and shown in [`clock-service.example.toml`](clock-service.example.toml). For setting up, checking, stopping and removing the clock service, see [Schedules and the clock](user/schedules-and-the-clock.md#4-run-the-clock-as-a-service); for rolling back, see [Updating and rolling back](user/updating-and-rolling-back.md#non-rule-rollback-checks); for `slimemold models` and `[jobs.models]` behaviour, see [Spores and levels](user/spores-and-levels.md#model-benchmarks-models-and-models-refresh).

## Lane loop mechanics

`slimemold clock run` runs a single-threaded `selectors` loop over the built-in lanes (`tick` + `nudge`, `poll`, `resources`, `waiting`, optional `models`) plus any `[[timed_jobs]]`:

- **`tick` + `nudge`:** run sequentially in one lane. `tick` is the primary step, so a `nudge` failure does not hide `tick`'s exit status. Pause-marker changes wake the lane immediately.
- **`poll`:** waits up to `wait_for_tick_secs` while `tick` is due or active, then proceeds anyway (`poll-wait-expired`).
- **`resources`:** runs with `low_priority_io = true` (`setiopolicy_np` `IOPOL_THROTTLE` on macOS) and `nice`.
- **`waiting`:** keeps `waiting serve --as-clock --exit-with-parent` running when enabled, restarting with bounded exponential backoff (`1s` to `30s`, reset after `30s` stable).
- **`models`:** created only when `[jobs.models]` is present and names `ARTIFICIAL_ANALYSIS_KEY`.
- **`[[timed_jobs]]`:** output defaults to `DEVNULL` (not stored on disk) unless `log_file` is set; exit code and `last_duration_secs` are still recorded in `clock status`.

## Narrow per-job secret isolation

Secrets never enter the supervisor's own environment, logs, state file, or unrelated jobs:

- Jobs with empty `required_secrets` and `optional_secrets` (such as `tick`, `nudge`, and `resources`) run without calling `[injector]`, receiving only `HOME`, `PATH`, `LANG`, and optional `SLIMEMOLD_ALERT_COMMAND` (plus caller `XDG_*`/`TMPDIR` vars when run interactively without `--as-clock`).
- The supervisor starts every job with umask `077`. Processes that the job starts itself inherit it unless they change it; one started by a separate server that already runs, such as tmux, has that server's umask.
- Jobs that declare secrets run through an isolated child trampoline (`python -I -B -m slimemold.commands.clock_exec`): `[injector].command` runs with stdout and stderr redirected to `/dev/null` so injector output never enters any log. The supervisor passes a fixed status pipe and, when the job captures logs, a log pipe to `clock_exec` as extra descriptors; `clock_exec` checks those pipes first (the status pipe must always be an open pipe, and the log pipe when the job has one) and binds them to stdout/stderr right before `os.execve` after re-verifying `clock-service.toml` trust, config SHA-256 digest, target argument digest, and `store_variable`, extracting **only** that job's `required_secrets` and `optional_secrets` and stripping everything else (including `[injector.env]` and unrelated tokens).
- **Injector descriptor rule:** `[injector].command` must pass on **every** inherited file descriptor to the command it launches — including the lane's lock descriptor, not only the two pipes — as shell `exec` and Go wrappers such as `sops exec-env` do (forwarding only the pipes would pass the pipe check while silently dropping the lane lock, letting a job run twice after a supervisor crash). In a Python injector, use `os.execvpe`/`os.execve` or pass `close_fds=False` to `subprocess.run()`. If the injector closes inherited pipes, `clock_exec` exits immediately with code `107` without running the job, and the supervisor logs `job-injector-failed` with `"reason": "descriptors-closed"`. If the injector closes descriptors and also replaces code `107` before the handover, it shows up as `job-injector-failed` without a reason; once the target has started, a replaced exit code only changes the job's own recorded exit and is not an injector failure.
- A missing required secret or an injector failure fails only that job and records a fixed event (`job-missing-secrets` naming only the missing variable names, `job-injector-failed`, or `job-exec-failed`) with the exit status, leaving all other lanes healthy.
- A job that receives keys could print them itself; the supervisor does not filter a job's own output.

## Trust, discovery, and conflict invariants

- **Boundary and plist targets:** the protected file rules for `clock-service.toml` are in [Configuration files](user/configuration-files.md#clock-servicetoml). A discovered LaunchAgent plist may be a symlink in `~/Library/LaunchAgents` pointing to a regular file (at most 64 KiB) in a protected directory, or a regular file in `/Library/LaunchAgents`; its resolved target and every parent directory must satisfy the same ownership and write protection (`0o022` clear). `write_plist` refuses symlinks.
- **Writable executables:** executables named in `[injector].command` or a job's `argv` are **not** refused if writable by the service account (the service account runs the injector itself). `slimemold clock plist` warns on stderr for each literal absolute path in `[injector].command`, `program` (when built-in jobs take secrets), or a secret-bearing job's `argv` whose file or parent directory is writable by the service account, but no warning is **not** a pass.
- **Automatic config reloads:** valid, trusted runtime edits trigger a `config-change` drain and exit `0`. Invalid or untrusted edits keep the loaded config running, log `supervisor-config-error`, and report `config_error` in `clock status` and `health`. Changes to only plist-baked settings (`log_dir`, `drain_limit_secs`, `session_type`) log `supervisor-config-plist-reload-needed` and keep running until the plist is reloaded.
- **Interactive runs:** without `--as-clock`, user-owned `~/.config/slimemold/clock-service.toml` is allowed along with `--state-dir`, `--entrypoint`, `--pause-marker`, and `--no-conflict-check` (see [`slimemold clock run`](user/commands.md#clock-run)).
- **LaunchAgent discovery:** `clock_install.discover()` scans `~/Library/LaunchAgents` and `/Library/LaunchAgents` for `*.slimemold-tick.plist` and `*.slimemold-clock.plist`, recognizing both supervised (`slimemold clock run`) and legacy (`slimemold-clock` wrapper) plists. Finding more than one distinct target plist fails discovery across `selfcheck`, `cycle`, and `health`.
- **Conflict detection:** `slimemold clock run` queries `launchctl list` and checks `--label` across both `user/<uid>/<label>` and `gui/<uid>/<label>` (even when absent from `launchctl list`) at startup (failing closed) and again roughly once a minute in the background. Loaded `*.slimemold-tick` and `*.slimemold-clock` labels other than `--label`, labels listed in `replaces`, `--label` loaded in both domains (even when both look like valid supervised clocks), and `--label` running something other than `slimemold clock run` all count as conflicts. An absent `gui/<uid>` domain (`112` with `Could not find domain for user gui: <uid>`) is treated as absent, while generic errors, wrong UIDs, and timeouts fail closed at startup (an unreadable `launchctl` response while running is ignored rather than wedging the service). A runtime conflict logs once (`supervisor-conflict`), sets `conflict_error`, fails `health`, blocks new work in every lane (including `resources` and `waiting`), drains running timed work, stops `waiting`, and resumes automatically once cleared.

## Supervisor log events and health

For inspection commands and log files, see [Schedules and the clock](user/schedules-and-the-clock.md#see-that-it-runs) and [the health contract](health-contract.md).

`tick.log` carries these supervisor lifecycle events: `supervisor-started`, `supervisor-drain`, `supervisor-pause-change`, `supervisor-config-error`, `supervisor-config-recovered`, `supervisor-config-plist-reload-needed`, `supervisor-conflict`, `supervisor-conflict-cleared`, `supervisor-lane-busy`, `supervisor-lane-cleared`, `supervisor-stopped`, `supervisor-start-error`, `job-missing-secrets`, `job-injector-failed`, `job-exec-failed`, and `job-other-groups-left`.

## Drain, signalling, and crash recovery

For how long `launchd` waits when stopping the clock, see [Schedules and the clock](user/schedules-and-the-clock.md#take-it-away-again-not-run-here).

- **Polling at rest:** the supervisor checks the `slimemold` executable, `clock-service.toml` (including parent directory trust), and `pause_marker` from `/etc/slimemold/clock.toml` once per second.
- **Drain behaviour:** on `upgrade` or `config-change` (or `SIGTERM`), the supervisor stops scheduling new runs (and will not start `nudge` after a finishing `tick`), cancels the always-on `waiting` lane immediately, lets running timed steps finish within their own timeouts under the shared `drain_limit_secs`, records each finished step, and exits `0`.
- **Child-group signalling:** when cancelling a child, the supervisor signals only the unreaped child's own process group (`SIGTERM`, then `SIGKILL` after `5s` if needed). Other process groups are left alone and reported via `job-other-groups-left`.
- **Crash recovery (`SIGKILL`):** the supervisor never signals processes based on `clock-supervisor.json`. Before spawning a child it takes a per-lane exclusive `flock` (`clock-lane-<lane>.lock` in the state directory) and hands the open descriptor to the child (`pass_fds`), which holds it until exit (Slime Mold's own subprocesses close extra descriptors by default, so spawned sessions never inherit it). `waiting serve` started by the supervisor runs with `--exit-with-parent`, noticing a lost parent even during a running collection and ending both its collection and itself. If a new supervisor starts while a previous timed step still holds its lane lock, the new supervisor logs `supervisor-lane-busy` once, reports it in `held_lanes`, runs all other lanes normally, and starts the held lane once the lock clears.

## Rollback compatibility notes

Rollback steps are in [Updating and rolling back](user/updating-and-rolling-back.md#non-rule-rollback-checks).

- `launcher.toml`, `config.toml`, `/etc/slimemold/clock.toml`, `history.sqlite3`, and scheduler journal files keep their exact formats across supervised and pre-supervisor builds.
- `clock-supervisor.json` keeps `schema_version = 1`; earlier supervised builds ignore the additive `conflict_error` and `held_lanes` fields as well as `clock-lane-*.lock` files, and pre-supervisor builds ignore `clock-supervisor.json`, `clock-supervisor.lock`, `clock-lane-*.lock`, and `clock-service.toml`.

## Architecture and invariants

- **Acyclic layout:** `runtime/log_rotate.py` (rotating log writer) and `runtime/process_group.py` (executable identity, unreaped child-group signalling, macOS `setpriority`/`setiopolicy_np`) have zero internal dependencies -> `scheduler/supervisor_state.py` (supervisor & per-lane `flock` locks, atomic `0o600` state) and `scheduler/supervisor.py` (`selectors` multi-lane engine + background conflict poll) -> `config/clock_service.py` & `config/clock_install.py` -> `diagnostics/{health,selfcheck}.py` -> `commands/clock_exec.py` & `commands/clock_service.py`.
- **Zero injector key leakage:** `[injector]` runs with stdout/stderr routed to `/dev/null`; `clock_exec` verifies config/args SHA-256 digests, scrubs unrelated variables, binds the job's log pipe to stdout/stderr right before `os.execve`, and reports missing keys or setup errors over a fixed status pipe. A job that receives keys could still print them itself.
- **Watchdog compatibility:** `schema_version = 1` on `health` and `selfcheck` is preserved; `supervisor` is additive, and `launchd_last_exit` is `null` when supervised.
