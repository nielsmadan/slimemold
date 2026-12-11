# watchdog

The deploy watchdog and kill switch for Slime Mold on the Mac Studio. It judges each Slime Mold deploy and rolls back a bad one, and its `pause` stops all autonomous work. It runs outside the agents' reach: as its own service user, from root-owned paths, with no network calls and no credentials. It reads Slime Mold only through the commands in [the health contract](../docs/health-contract.md) and never links Slime Mold's code, so a broken Slime Mold, Python, mise or Homebrew cannot break it.

## How it judges a deploy

Every `poll_interval_secs` the watchdog runs Slime Mold's `--version`. A version it has not seen starts a new deploy:

1. **Self-check.** It runs `selfcheck --json` at that poll, cut off after `selfcheck_deadline_secs`. A failed check, or a self-check that cannot start, times out, exits with a code other than 0 or 1, or prints no document, is a failure. A self-check it cannot judge runs again at the next poll.
2. **Health window.** For `window_secs` after the deploy it runs `health --json` at every poll. Reaching `failed_runs_for_rollback` failed job runs, or `missed_slots_for_rollback` missed scheduler slots, in the window is a failure. Both default to 1 and can be at most 100. A run counts once by its job and start time, however many polls report it and whether launchd or Slime Mold reported it, so a failure followed by a successful run still counts.
3. **Verdict.** A failure rolls back once, to the last version that passed, by running the `rollback` command with that version. A window that ends without failure promotes the version to last good.

A build from a commit of main prints its version as `X.Y.Z+COMMIT` (`0.2.0+af23184a7120`) and is a deploy of its own, checked and judged like a release. The watchdog never rolls such a build back and never rolls back to one: when the failed version or the last good one is a build from a commit, it raises `rollback_withheld`, names the last good version and leaves the install alone. Rolling back between those builds is done by hand.

After a rollback the watchdog is **pinned** to the good version: it never rolls back again, and a later failure of the good version, or of any version up to the rejected one, only alerts. A release newer than the rejected version clears the pin, and so does `clear-pin`; a build from a commit counts as its release. A rollback command that fails is recorded and alerted, and is not retried, even after `clear-pin`. A watchdog stopped while a rollback ran records that rollback as failed at its next poll.

A document whose `schema_version` the watchdog does not know, health from another version, health that lists no jobs, or a job reported unhealthy without a failed run or missed slot in the same document means it cannot judge: it alerts and does nothing else.

The state file keeps what the verdict needs: the failed runs and missed slots seen in the window and the latest reading, not every health document.

**Limits.** The watchdog trusts what Slime Mold reports, and Slime Mold runs as the shared user, so an agent that forges its output can force one rollback, hide failures or promote a version. A deploy that breaks `slimemold --version` is not detected as a deploy: the watchdog alerts `cant_judge` once and acts on nothing until a version reads again.

## Alerts

Alerts go to the log and, when `commands.alert` is set, to that command as one JSON object on stdin:

```json
{"schema_version": 1, "event": "rollback", "version": "0.2.0", "target": "0.1.0", "message": "rolling back 0.2.0 to 0.1.0: ...", "at": 1800000000}
```

| `event` | When |
|---|---|
| `rollback` | A rollback is about to run; `version` is the rejected version, `target` the good one |
| `rolled_back` | The rollback command succeeded |
| `rollback_failed` | The rollback command failed or timed out, or the watchdog stopped while it ran |
| `rollback_withheld` | A rollback is due but is not run: the kill switch is on, and it runs at the first poll after `resume`; or a build from a commit is involved, and it is left to a person |
| `pinned_failure` | A version is failing while pinned; there is no second rollback |
| `cant_judge` | The watchdog cannot judge the deploy, cannot read the installed version, or cannot work at all (`version` is `null` in the last two) |

`version` and `target` are `null` when they do not apply. The same alert is not sent again until the situation changes. Rate-limiting belongs to whatever receives the alerts.

## Kill switch

```sh
sudo -u _watchdog /usr/local/libexec/watchdog/watchdog pause --reason "looking into a deploy"
sudo -u _watchdog /usr/local/libexec/watchdog/watchdog resume
/usr/local/libexec/watchdog/watchdog status          # or status --json
sudo -u _watchdog /usr/local/libexec/watchdog/watchdog clear-pin
```

Run them over SSH as the admin account. `--config` (default `/etc/watchdog/config.toml`) goes before the command.

- `pause` writes the pause marker with who paused, when and why, then runs each `commands.pause` argv, which boots out the clock's LaunchAgent. Slime Mold's scheduled ticks refuse to run while the marker exists; people's own sessions keep running. Pausing again keeps the first record and runs the pause commands again, in case an agent loaded a LaunchAgent again. `pause` needs neither the daemon nor its state file, so it works while the daemon is busy or its state is unreadable.
- While paused the watchdog runs neither the self-check nor health. Runs and slots during the pause do not count, and the health window is extended by the pause. The watchdog takes a pause to end at the last poll that saw the marker, so a run that fails between `resume` and the next poll still counts. A rollback that became due just as the pause began is withheld until the first poll after `resume`.
- `resume` removes the marker and runs each `commands.resume` argv. Resuming when not paused does nothing and exits 0. When the marker's path cannot be checked, as when a file stands where its directory should be, `status` reports it as paused by `unknown`, as Slime Mold treats it, and `resume` fails until the path is fixed.
- Exit status: 0 done; 1 nothing was changed; 2 usage error; 3 the pause or resume took effect, but writing the marker or one of its commands failed. A `pause` whose marker write and pause commands all failed exits 1.
- `status --json` prints one object with `schema_version` 1: `paused` (the marker's record or `null`), `deploy_version`, `stage` (`no_deploy`, `awaiting_selfcheck`, `in_window`, `passed`, `rollback_due`, `rolling_back`, `rolled_back`, `rollback_failed`, `rollback_withheld`, `pinned`, `pinned_failure` or `cant_judge`), `stage_detail`, `window_ends_at` (only while awaiting the self-check or in the window), `last_alert` (the last alert the watchdog raised: `event`, `version`, `target`, `message` and `at`), `last_good` and `pin`. Times are Unix seconds.
- A Telegram gateway can drive the same commands later, and can receive alerts through `commands.alert`.

## Config

[`config.example.toml`](config.example.toml) is the Studio's config. Every command is an argv list with an absolute program path, never a shell string, and runs with only `PATH=/usr/bin:/bin:/usr/sbin:/sbin` in its environment. `{version}` in `commands.rollback` is replaced by the target version. The pause marker's path is read from `pause_marker` in the file `clock_policy` names, the same one Slime Mold reads. The self-check runs under `selfcheck_deadline_secs`, the rollback under `rollback_timeout_secs`, and every other command under `command_timeout_secs`. At a timeout the watchdog stops the command's process group; a process left behind that runs as another user, as anything under `sudo -u` can, keeps running, and the watchdog abandons its output.

The watchdog refuses unknown keys, and refuses the config or the clock policy when the file is a symlink, is owned by anyone but root or the user the watchdog runs as, or the file or its directory is writable by group or others.

## Install on the Mac Studio

Everything here runs as the admin account; nothing is under `/opt/homebrew`, `/opt/tools` or anywhere the shared user can write.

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

4. **Config.** Read `config.example.toml` from that clone, then `sudo install -o root -g wheel -m 644 config.example.toml /etc/watchdog/config.toml`, and check the shared user's UID in the `gui/501` lines with `id -u nielsmadan`.

5. **Sudoers.** The fixed commands the service user may run, in `/etc/sudoers.d/watchdog` (root, mode 440, checked with `sudo visudo -cf`):

   ```
   _watchdog ALL=(nielsmadan) NOPASSWD: /opt/bin/slimemold --version, /opt/bin/slimemold health --json, /opt/bin/slimemold selfcheck --json
   _watchdog ALL=(deploy) NOPASSWD: /opt/rc/bin/studio-tool install slimemold *
   _watchdog ALL=(root) NOPASSWD: /bin/launchctl bootout gui/501/com.nielsmadan.slimemold-tick, /bin/launchctl bootstrap gui/501 /opt/rc/launchd/com.nielsmadan.slimemold-tick.plist
   ```

   The rollback line needs Slime Mold in rc's `studio-tool`. In sudoers `*` matches any text, spaces included; `studio-tool` itself refuses anything but exactly three arguments and a `X.Y.Z` version. With sudo 1.9.10 or later, a regular expression narrows the line itself: `^/opt/rc/bin/studio-tool install slimemold [0-9]+\.[0-9]+\.[0-9]+$`.

6. **Slime Mold's side.** First upgrade Slime Mold to a version that implements the health contract, including `pause_marker`; an older one refuses the key. Then add `pause_marker = "/var/db/watchdog/paused"` to `/etc/slimemold/clock.toml`. The watchdog reads the path from there.

7. **LaunchDaemon.**

   ```sh
   sudo install -o root -g wheel -m 644 launchd/com.nielsmadan.watchdog.plist /Library/LaunchDaemons/
   sudo launchctl bootstrap system /Library/LaunchDaemons/com.nielsmadan.watchdog.plist
   ```

   The log is `/var/log/watchdog/watchdog.log`; a line in `/etc/newsyslog.d/watchdog.conf` such as `/var/log/watchdog/watchdog.log _watchdog:wheel 644 3 1024 * N` rotates it.

**Upgrade:** build the new commit, install the binary as in step 3, then `sudo launchctl kickstart -k system/com.nielsmadan.watchdog`. The state carries over; a watchdog that does not know the state file's `schema_version` stops judging and alerts instead of guessing.

**Upgrading to this version.** Upgrade the watchdog before deploying a Slime Mold build that prints `X.Y.Z+COMMIT`: the previous watchdog cannot read that version line and alerts `cant_judge` until it is upgraded. The state file keeps its schema, and no pin ever names a build from a commit, because none is rolled back. A previous watchdog put back in place reads the state but not the version line, so it alerts `cant_judge` for as long as a build from a commit is installed.

**Clear the pin** when the rejected version should be judged again without a newer release: `sudo -u _watchdog /usr/local/libexec/watchdog/watchdog clear-pin`.

The shared user can change what `studio-tool` does by deploying rc through `studio-deploy rc`, which takes only rc's default branch from GitHub. The rollback command is therefore only as trusted as rc's protected branch.

## Development

```sh
just check-watchdog   # cargo fmt --check, clippy with -D warnings, cargo test; part of just check
```

The toolchain is pinned in `rust-toolchain.toml`. The crate keeps to a few dependencies (serde, serde_json, toml and rustix), with a hand-written argument parser and UTC formatter, because it runs privileged and every dependency is code it trusts. The decision logic in `src/verdict.rs` takes state, readings and config as data and returns a verdict and the actions to take; `tests/verdict.rs` drives it through the fixtures in `tests/fixtures/`. `tests/daemon.rs` and `tests/killswitch.rs` drive the real loop and kill switch against a fake deploy directory and stub commands, and `tests/cli.rs` runs the built binary for its exit statuses. The watchdog has no release process of its own yet; it is built from a reviewed commit.
