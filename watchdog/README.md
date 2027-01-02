# watchdog

The deploy watchdog and kill switch for Slime Mold on the Mac Studio. It checks each Slime Mold deploy, goes on watching the clock's health afterwards, and alerts on failures. Its `pause` stops all autonomous work. It runs outside the agents' reach: as its own service user, from root-owned paths, with no network calls and no credentials. It reads Slime Mold only through the commands in [the health contract](../docs/health-contract.md) and never links Slime Mold's code, so a broken Slime Mold, Python, mise or Homebrew cannot break it.

## How it judges a deploy

Every `poll_interval_secs` the watchdog runs Slime Mold's `--version`. A version it has not seen starts a new deploy:

1. **Self-check.** It runs `selfcheck --json` at that poll, cut off after `selfcheck_deadline_secs`. A failed check, or a self-check that cannot start, times out, exits with a code other than 0 or 1, or prints no document, is a failure. A self-check it cannot judge runs again at the next poll.
2. **Health window.** For `window_secs` after the deploy it runs `health --json` at every poll. Reaching `failed_runs_for_rollback` failed job runs, or `missed_slots_for_rollback` missed scheduler slots, in the window is a failure. Both default to 1 and can be at most 100. A run counts once by its job and start time, however many polls report it and whether launchd or Slime Mold reported it, so a failure followed by a successful run still counts. The alert names only the runs that reached the threshold, so a job that goes on failing raises it once. A job with no successful run for more than two of its intervals is reported as well, whatever failed before.
3. **Verdict.** A failed check alerts and names the last version that passed, if there is one. A window that ends without failure promotes the current version to last good. After a pause, that waits until the clock has run again.
4. **Afterwards.** It goes on reading `health --json` at every poll until the next version, whatever the self-check and the verdict were. A job that is unhealthy for any reason, such as a clock that has stopped, and a missed steward restart still alert. They no longer change the verdict or the last good version.

A commit build prints its version as `X.Y.Z+COMMIT` (`0.2.0+af23184a7120`) and is a deploy of its own, checked and judged like a release.

**Rollback is manual for every build.** Diagnose and repair first: a failure inside the window does not show that the deploy caused it. If a rollback is still needed, get explicit administrator approval and verify the exact retained install and its compatibility with the current clock policy. The watchdog never runs a rollback or creates a pin.

Existing pins and rollback outcomes are still read from schema-1 state. A release newer than a pinned, rejected version clears the pin, as does `clear-pin`. A commit build counts as its release for this comparison. A previously interrupted rollback is recorded as failed at the next poll; it is never retried.

A document whose `schema_version` the watchdog does not know, health from another version, health that lists no jobs, or a job reported unhealthy without a failed run or missed slot in the same document means it cannot judge: it alerts and does nothing else.

A steward restart still pending at its recovery deadline can raise `cant_judge`, naming the steward and scheduled time. It does not add a failed clock run or missed scheduler slot. The watchdog excludes deadlines in confirmed pauses. New health diagnostics are included in one alert per poll, independently of any existing deploy failure.

The state file keeps the deploy's failed runs and missed slots, the latest reading and the keys of health diagnostics already reported. It does not keep every health document.

**Limits.** The watchdog trusts what Slime Mold reports, and Slime Mold runs as the shared user, so forged output can hide failures or promote a version. A deploy that breaks `slimemold --version` is not detected as a deploy: the watchdog alerts `cant_judge` once and acts on nothing until a version reads again.

## Alerts

Alerts go to the log and, when `commands.alert` is set, to that command as one JSON object on stdin:

```json
{"schema_version": 1, "event": "rollback_withheld", "version": "0.2.0", "target": "0.1.0", "message": "0.2.0: self-check failed; rollback to 0.1.0 withheld: diagnose and repair first; operator approval required", "at": 1800000000}
```

| `event` | When |
|---|---|
| `rollback_withheld` | A deploy check failed and there is a different last known good version. `target` names that version; no action is scheduled |
| `rollback_failed` | An older watchdog left a rollback in progress; check the installed version |
| `rollback`, `rolled_back` | Historical alerts kept in older state |
| `pinned_failure` | A version is failing while pinned; there is no second rollback |
| `cant_judge` | The watchdog cannot judge the deploy, cannot read the installed version, or cannot work at all (`version` is `null` in the last two) |

`version` and `target` are `null` when they do not apply. A health issue is reported once until it clears or changes; a restart miss is reported once per slot in the deploy window. Changing elapsed time in a stale job's message does not raise a new alert. A job that recovers and fails again is reported again. An alert whose command failed is raised again at the next poll if the problem still exists; the alerts that were accepted are not repeated. After a pause, a job has three of its intervals to run again before it is reported. Rate-limiting belongs to whatever receives the alerts.

## Kill switch

```sh
sudo -u _watchdog /usr/local/libexec/watchdog/watchdog pause --reason "looking into a deploy"
sudo -u _watchdog /usr/local/libexec/watchdog/watchdog resume
/usr/local/libexec/watchdog/watchdog status          # or status --json
sudo -u _watchdog /usr/local/libexec/watchdog/watchdog clear-pin
```

Run them over SSH as the admin account. `--config` (default `/etc/watchdog/config.toml`) goes before the command.

- `pause` writes the pause marker with who paused, when and why, then runs each `commands.pause` argv, which boots out the clock's LaunchAgent. Slime Mold's scheduled ticks refuse to run while the marker exists; people's own sessions keep running. A marker written by other means may carry a shutdown request, which a tick that is still loaded serves ([health contract](../docs/health-contract.md#pause-marker)); this command writes none. Pausing again keeps the first record and runs the pause commands again, in case an agent loaded a LaunchAgent again. If the marker cannot be checked, `pause` reports the check failure and still runs the pause commands. `pause` needs neither the daemon nor its state file, so it works while the daemon is busy or its state is unreadable.
- While paused the watchdog runs neither the self-check nor health. Runs and slots during the pause do not count, and the health window is extended by the pause. Confirmed absence ends an observed pause at the last poll that saw the marker, so a run that fails between `resume` and the next poll still counts.
- When the watchdog cannot verify the marker directory or check the marker, `status` shows `unknown (work held)` and the reason. The daemon withholds deploy verdicts and leaves the last recorded pause observation intact. Its error alert is sent once until the error changes or a poll succeeds. If the marker is seen again, it continues the recorded pause. If its absence is confirmed, the last confirmed sighting ends the pause.
- The watchdog's own `pause` and `resume` need a marker directory that its user can write. Where another command owns the marker, as a root-owned one does that writes a [shutdown request](../docs/health-contract.md#pause-marker), leave `commands.pause` and `commands.resume` out: the watchdog then only reads the marker, and that command is the kill switch. [`slimemold-fleet`](#stop-and-start-the-fleet) is such a command.
- `resume` removes the marker and runs each `commands.resume` argv. Confirmed absence needs no action and exits 0. If the marker cannot be checked, `resume` explains the failure and exits 1 before running any resume commands. If the directory becomes unverifiable immediately after the marker is removed, `resume` reports a partial result and exits 3. Restore the directory, run `pause` to recreate the marker, then run `resume`.
- Exit status: 0 done; 1 nothing was changed; 2 usage error; 3 a marker or service change took effect, but the operation could not complete. A `pause` whose marker write and pause commands all failed exits 1.
- `status --json` prints one object with `schema_version` 1: `paused` (the marker's record or `null` for confirmed absence), `deploy_version`, `stage` (`no_deploy`, `awaiting_selfcheck`, `in_window`, `passed`, `rolling_back`, `rolled_back`, `rollback_failed`, `rollback_withheld`, `pinned`, `pinned_failure` or `cant_judge`), `stage_detail`, `window_ends_at` (only while awaiting the self-check or in the window), `last_alert` (the last alert the watchdog raised: `event`, `version`, `target`, `message` and `at`), `last_good` and `pin`. An unknown pause state adds `pause_error` with the cause, sets `stage` to `cant_judge`, and includes a `paused` record with `by: "unknown"` for existing readers. Times are Unix seconds.
- A Telegram gateway can drive the same commands later, and can receive alerts through `commands.alert`.

## Stop and start the fleet

`slimemold-fleet` is a second program in this crate. It lets an administrator stop the fleet and start it again, and it works without the watchdog: it needs no config, service or command of it.

```sh
sudo slimemold-fleet stop "moving the machine"   # until someone runs start
sudo slimemold-fleet stop --until-boot           # until the next boot
sudo slimemold-fleet start
sudo slimemold-fleet check                       # is it set up? changes nothing
```

It only writes and removes the pause marker. The clock does the rest at its next runs: while the request stands it asks the sessions on its recipient list to save and exit, and once the marker is gone it starts the recorded ones ([a shutdown on request](../docs/user/pausing-and-stopping.md)). A session outside that list is not asked and goes on. As the fleet's user, `slimemold cycle status` shows how far it is. The command does not check that the sessions have ended, so look before you power the machine off.

- `stop` pauses starts and requests a shutdown, with a new request ID each time. It replaces any pause that stands and says so, so a later `stop --until-boot` also shortens an indefinite pause. The reason takes at most 500 characters and the whole marker at most 4096 bytes.
- `start` removes the marker, whoever wrote it. Without one it prints `not paused` and exits 0. If another `stop` comes in while it waits for its turn, that newer pause stays and `start` exits 1.
- `boot` is for a job that runs once at startup, as root. It lifts a pause only if that was set with `--until-boot`, and both the time in the marker and the file's last change lie before this boot. Anything else stays, and the output says why. It goes by the system clock: a pause set while the clock ran ahead can stay. Without such a job, a pause set with `--until-boot` lasts until `start`.
- `check` tests the clock policy and the marker's directory the way the other commands do. It also refuses a policy file, a directory on the way or a marker directory whose mode shuts out both its group and others, since the clock could not use it. It cannot tell whether the clock's user is in that group or what an access control list adds, so `ready` is no promise that the clock can read them. It creates nothing and does not judge what an existing marker holds.
- Exit status: 0 done, also when nothing had to change, as when `boot` leaves a pause in place; 1 refused or failed, nothing was changed; 2 usage error; 3 the change took effect, but the operation could not complete.

It runs as root only, and takes the marker's path from `pause_marker` in `/etc/slimemold/clock.toml` and from nowhere else. That directory must exist, and it and every directory above it must be owned by root and closed to writes by group and others. A directory the watchdog's own user owns is refused; there, use the watchdog's `pause`. Let no other program write the marker: `stop`, `start` and `boot` take turns through a lock file next to it, which others do not know. The clock's LaunchAgent must stay loaded, because its ticks serve the request.

Build it as in [step 3 below](#install-on-the-mac-studio), alone with `cargo build --release --locked --bin slimemold-fleet`, and install `target/release/slimemold-fleet` owned by root with mode 755, in a directory only root can write. The LaunchDaemon that runs `slimemold-fleet boot` with `RunAtLoad` and without `KeepAlive`, and any sudo rule, are the site's to add.

## Config

[`config.example.toml`](config.example.toml) is a config for a machine where another command owns the pause marker. Every command is an argv list with an absolute program path, never a shell string, and runs with only `PATH=/usr/bin:/bin:/usr/sbin:/sbin` in its environment. The pause marker's path is read from `pause_marker` in the file `clock_policy` names, the same one Slime Mold reads. The self-check runs under `selfcheck_deadline_secs` and every other command under `command_timeout_secs`. At a timeout the watchdog stops the command's process group; a process left behind that runs as another user, as anything under `sudo -u` can, keeps running, and the watchdog abandons its output.

The watchdog opens the configured marker directory, looks up the marker relative to that directory, and checks that the configured path still resolves to the same directory. The installation must protect that directory from writes by the shared user. Slime Mold's clock checks those protections under the shared user's identity.

Existing configs with `commands.rollback` and `rollback_timeout_secs` still load. Those settings are inert; they are not needed in a new config.

The watchdog refuses unknown keys, and refuses the config or the clock policy when the file is a symlink, is owned by anyone but root or the user the watchdog runs as, or the file or its directory is writable by group or others.

## Install on the Mac Studio

On the Studio, `bin/studio-watchdog` in the `rc` repository does these steps. Everything here runs as the admin account; nothing is under `/opt/homebrew`, `/opt/tools` or anywhere the shared user can write.

1. **Service user.** Create a hidden `_watchdog` user and group the way `bin/system-install` in rc creates `deploy`, with a free ID between 401 and 499 (`dscl . -list /Users UniqueID` and `dscl . -list /Groups PrimaryGroupID` show the ones in use):

   ```sh
   sudo dseditgroup -o create -i <id> _watchdog
   sudo dscl . -create /Users/_watchdog
   sudo dscl . -create /Users/_watchdog UniqueID <id>
   sudo dscl . -create /Users/_watchdog PrimaryGroupID <id>
   sudo dscl . -create /Users/_watchdog UserShell /usr/bin/false
   sudo dscl . -create /Users/_watchdog NFSHomeDirectory /var/empty
   sudo dscl . -create /Users/_watchdog RealName "Slime Mold watchdog"
   sudo dscl . -create /Users/_watchdog Password '*'
   sudo dscl . -create /Users/_watchdog IsHidden 1
   ```

2. **Directories.** The state directory holds the state and the pause marker. The shared user can read it but not write it:

   ```sh
   sudo install -d -o root -g wheel -m 755 /usr/local/libexec/watchdog /etc/watchdog
   sudo install -d -o _watchdog -g wheel -m 755 /var/db/watchdog /var/log/watchdog
   ```

3. **Binary.** Build from a fresh clone in a directory the shared user cannot write, at a commit of `main` you have reviewed, with the pinned toolchain; then install it root-owned:

   ```sh
   git clone https://github.com/nielsmadan/slimemold.git && cd slimemold
   git checkout <commit> && cd watchdog && cargo build --release --locked
   sudo install -o root -g wheel -m 755 target/release/watchdog /usr/local/libexec/watchdog/watchdog
   ```

4. **Config.** Read `config.example.toml` from that clone, then `sudo install -o root -g wheel -m 644 config.example.toml /etc/watchdog/config.toml`. Install the command that `commands.alert` names, root-owned; it turns the JSON object on its stdin into a message and exits 0 only once the message is accepted.

5. **Sudoers.** The fixed commands the service user may run, in `/etc/sudoers.d/watchdog` (root, mode 440, checked with `sudo visudo -cf`):

   ```
   _watchdog ALL=(nielsmadan) NOPASSWD: /opt/bin/slimemold --version, /opt/bin/slimemold health --json, /opt/bin/slimemold selfcheck --json
   ```

   Add what the alert command needs. Only a watchdog that pauses by itself needs root, for its `commands.pause` and `commands.resume`, targeting the domain where the clock is actually loaded (`user/<uid>` for the default `session_type = "Background"`, or `gui/<uid>` for `session_type = "Aqua"`, for example `/bin/launchctl bootout gui/<uid>/<clock label>` and `/bin/launchctl bootstrap gui/<uid> <clock plist>` on legacy Aqua installs).

   Remove any existing watchdog sudoers grant for installing or activating Slime Mold before starting this version. That grant is not needed for a manual rollback.

6. **Slime Mold's side.** First upgrade Slime Mold to a version that implements the health contract, including `pause_marker`; an older one refuses the key. Then set `pause_marker` in `/etc/slimemold/clock.toml`, which the watchdog reads too: `/var/db/watchdog/paused` if the watchdog pauses by itself, or the path the other command writes, in a directory the watchdog's user can read.

7. **LaunchDaemon.**

   ```sh
   sudo install -o root -g wheel -m 644 launchd/com.nielsmadan.watchdog.plist /Library/LaunchDaemons/
   sudo launchctl bootstrap system /Library/LaunchDaemons/com.nielsmadan.watchdog.plist
   ```

   The log is `/var/log/watchdog/watchdog.log`; a line in `/etc/newsyslog.d/watchdog.conf` such as `/var/log/watchdog/watchdog.log _watchdog:wheel 644 3 1024 * N` rotates it.

**Upgrade:** build the new commit, install the binary as in step 3, then `sudo launchctl kickstart -k system/com.nielsmadan.watchdog`. The state carries over; a watchdog that does not know the state file's `schema_version` stops judging and alerts instead of guessing.

**Commit-build compatibility.** Use a watchdog that understands `X.Y.Z+COMMIT` before putting a commit build under observation. A watchdog without that parser cannot judge a commit build, even though it can read the schema-1 state file. That file may hold a suffixed `last_good` even after the current Slime Mold build changes back to a release. Keep the compatible reader or restore compatible pre-upgrade state. On the Studio, do not restore a watchdog's unattended rollback privileges.

**Clear the pin** when the rejected version should be judged again without a newer release: `sudo -u _watchdog /usr/local/libexec/watchdog/watchdog clear-pin`.

## Development

```sh
just check-watchdog   # cargo fmt --check, clippy with -D warnings, cargo test; part of just check
```

The toolchain is pinned in `rust-toolchain.toml`. The crate keeps to a few dependencies (serde, serde_json, toml and rustix), with a hand-written argument parser and UTC formatter, because it runs privileged and every dependency is code it trusts. The decision logic in `src/verdict.rs` takes state, readings and config as data and returns a verdict and the actions to take; `tests/verdict.rs` drives it through the fixtures in `tests/fixtures/`. `tests/daemon.rs` and `tests/killswitch.rs` drive the real loop and kill switch against a fake deploy directory and stub commands, and `tests/cli.rs` runs the built binary for its exit statuses. `tests/fleet.rs` drives `slimemold-fleet`'s library on disposable directories and runs the binary only for what it refuses, since its paths are fixed; run the tests as an ordinary user. `tests/fixtures/shutdown_marker.json` is the marker it writes, and Slime Mold's own tests read the same file. The watchdog has no release process of its own yet; it is built from a reviewed commit.
