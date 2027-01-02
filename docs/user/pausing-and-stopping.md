# Pausing and stopping

> [!WARNING]
> Slime Mold is pre-alpha. It runs on one Mac today, and commands, files and formats change without
> notice. Follow this page to try it out, not to depend on it.

At the end of this page you can stop all new agent starts and keep them stopped, end every running
fleet session in order, check whether anything is still running or unsaved, and bring the fleet
back.

For the [Getting started](getting-started.md) setup:

```sh
sudo touch /etc/slimemold/paused   # pause new starts
sudo rm /etc/slimemold/paused      # allow new starts again
slimemold policy start-check       # check whether starts are allowed
```

On that setup, pause with the marker, end `gardener` by hand as in
[Day-to-day operation](day-to-day-operation.md#7-stop-one-agent), and check with
`slimemold cycle status`. `slimemold cycle shutdown` needs a recipient list; see
[Schedules and the clock](schedules-and-the-clock.md#2-set-the-recipient-list).

**You need:**

- `pause_marker` set in `/etc/slimemold/clock.toml` (step 3 of [Getting started](getting-started.md)
  sets it to `/etc/slimemold/paused`). Without `pause_marker` there is no pause switch and
  `slimemold cycle shutdown` cannot run;
- administrator (`sudo`) access on the Mac to create or remove the pause marker.

If you only want to stop or restart one agent, follow [Day-to-day operation](day-to-day-operation.md)
instead.

> [!NOTE]
> The pause marker and `/etc/slimemold/clock.toml` are always the real administrator-owned files on
> this Mac, even inside a throwaway home. Because of that, **none of the pause, resume, shutdown or
> start commands on this page were run against a live fleet** when writing it: `slimemold-fleet`,
> `watchdog pause`/`resume`, `sudo touch`/`rm` on the marker, `cycle shutdown` and `cycle start` are
> described from the code, `--help`, [`watchdog/README.md`](../../watchdog/README.md) and
> [`docs/health-contract.md`](../health-contract.md). Only the read-only `slimemold policy
> start-check` and `slimemold cycle status` were run.

## 1. Stop all starts and keep them stopped

There is no `slimemold pause` or `slimemold resume` command. Starts are paused by placing the pause
marker file named by `pause_marker` in `/etc/slimemold/clock.toml` (a file only an administrator
can change). While that marker exists, `slimemold launch`, `slimemold tick --as-clock`,
`slimemold nudge --as-clock`, `slimemold attach` auto-starts, `attach --fork`/`--side`,
`slimemold fork start`, `slimemold cycle start` and `slimemold restart --apply` (whether run from a
terminal or by an agent listed in `/etc/slimemold/restart.toml`) all refuse to start
anything.

Pick the command that matches how your Mac manages the marker:

| Setup | Pause | Resume |
| --- | --- | --- |
| [Getting started](getting-started.md) (no watchdog or `slimemold-fleet`) | `sudo touch /etc/slimemold/paused` | `sudo rm /etc/slimemold/paused` |
| `slimemold-fleet` installed (with or without watchdog) | `sudo slimemold-fleet stop "reason"` | `sudo slimemold-fleet start` |
| `slimemold-fleet`, only until the next reboot | `sudo slimemold-fleet stop --until-boot` | automatic at boot if the `boot` job is installed, else `sudo slimemold-fleet start` |
| Watchdog owns the marker directly | `sudo -u _watchdog /usr/local/libexec/watchdog/watchdog pause --reason "reason"` | `sudo -u _watchdog /usr/local/libexec/watchdog/watchdog resume` |

Do not mix two writers on the same marker. `slimemold-fleet` takes a lock next to the marker and
requires a root-owned directory; the watchdog's `pause`/`resume` require a directory writable by
`_watchdog`.

`slimemold-fleet stop` does two things: it pauses starts immediately, and it writes a shutdown
request into the marker. While the clock's LaunchAgent stays loaded, each applied service tick asks
every bound session on the clock's recipient list to save and exit (for up to 12 hours), without
forcing any session closed. It does not wait for sessions to exit, so check step 4 before powering
the Mac off.

The watchdog's `pause` writes a plain pause marker (no shutdown request) and runs its configured
`commands.pause` commands, which typically unload the clock's LaunchAgent.

**If the marker directory itself is damaged or writable by the fleet user, group or others,** Slime
Mold treats starts as paused (`unavailable`, exit 69) until an administrator repairs the directory.
Removing the marker does not fix an `unavailable` directory.

## 2. Check whether it is paused

Run as your normal fleet user:

```sh
slimemold policy start-check
```

```json
{"schema_version": 1, "decision": "paused", "reason": "pause marker present"}
```

| Exit code | `decision` | Meaning |
| --- | --- | --- |
| `0` | `"allowed"` | No marker present; starts are allowed |
| `75` | `"paused"` | Pause marker is present; starts are held |
| `69` | `"unavailable"` | Clock policy or marker directory cannot be verified; starts are held |

Other ways to see pause state:

- `slimemold cycle status` prints `Starts: paused`, `Starts: not paused` or `Starts: unknown` on its
  first line.
- `/usr/local/libexec/watchdog/watchdog status` (when the watchdog is installed) shows whether it
  sees the marker or `unknown (work held)`.
- `slimemold restart NAME` (preview, without `--apply`, for an agent on the recipient list)
  mentions a pause that would hold it.
- `slimemold health --json` includes `latest_pause`, showing the last applied clock hold observed in
  the past 24 hours (an observation, not necessarily the current state).

## 3. What a pause does not stop

A pause holds new launches and service ticks at command entry. It does **not** stop:

- **Sessions already running.** Agents, spores, side sessions, forks and your own terminal sessions
  keep running until they exit or you shut them down (step 4).
- **Work a tick already admitted.** Only new commands check the marker.
- **Interactive `slimemold tick` and `slimemold nudge`** run by hand without `--as-clock`.
- **Messages sent to already-running sessions** (for example `bellhop send` without starting a new
  session).
- **A shutdown request inside the marker.** While the clock's LaunchAgent stays loaded, an applied
  service tick still serves a `"request": "shutdown"` marker written by `slimemold-fleet stop`.

If the watchdog's `commands.pause` unloads the clock's LaunchAgent, no service ticks run at all, so
a shutdown request is not served until the clock is loaded again.

## 4. Check what is open and end what runs

First check what is still running or unsaved (changes nothing):

```sh
slimemold cycle status
```

```text
Starts: not paused
Sessions bound: 1
  gardener  claude  8f4fe7e2-12fa-4c6b-b8f1-b9b656f13ad8
Worktrees with unsaved work: 0
Open:
  starts are not paused
  sessions still bound: gardener
Not checked, look yourself:
  unmanaged sessions not reported by hooklinesinker or not verified against a local process
  whether the remotes still hold the branches: commits are compared with what was last fetched
  tmux servers and other processes the sessions left running
  repositories outside the configured working directories unless --repo or --split-repo names them
```

It reports:

- whether starts are paused;
- live Bellhop bindings (and separately, stale bindings whose process has ended);
- verified unmanaged local sessions (never stopped by `cycle shutdown`);
- leftover-session status if it is not `ok`;
- git worktrees in your configured working directories that have uncommitted, untracked or unpushed
  work (add `--repo PATH` or `--split-repo GIT_DIR WORK_TREE` for extra repositories).

It ends with what is open (or `Nothing is open among what was checked.`) and always lists what it
could not check (for example, remotes are not contacted, and extra tmux processes are not listed).
Add `--json` for machine-readable output.

Then, once the pause marker is set, ask every bound fleet session to save and exit:

```sh
slimemold cycle shutdown
```

Run it from your terminal, outside any agent session. It refuses unless the pause marker is set and
at least one agent is allowed by both the administrator policy (`/etc/slimemold/clock.toml`) and the
recipient list (`recipients.toml` or `clock_recipients` in `clock.toml`). In the
[Getting started](getting-started.md) setup there is no recipient list yet, so `cycle shutdown`
refuses with exit 2; end `gardener` by hand as in
[Day-to-day operation](day-to-day-operation.md#7-stop-one-agent) instead.

When it runs, `cycle shutdown` records the shutdown in `cycle.json` (in the clock state directory,
`~/.local/state/slimemold/clock`), asks every bound session on the recipient list or in
`agents_dir` (including agents started with `attach`, but not hand-written Bellhop entries outside
both) to push, save memory, mark itself away and exit, and waits up to 600 seconds
(`--wait SECONDS` changes that). Unmanaged sessions are never asked or ended.

If a shutdown was interrupted or timed out, running `slimemold cycle shutdown` again continues the
same shutdown for 12 hours. A finished shutdown rolls the previous record into `cycle.previous.json`
when it is older than 12 hours.

### If a session does not exit in time

Two options close the tmux pane of any session asked in this run that still runs after the wait. Both
require the wait to be at least 90 seconds (the default `600` satisfies this; `--wait` below `90` is
refused), and you can pass only one of them:

- **`slimemold cycle shutdown --force`:** closes panes of sessions that had their notice seen in
  their transcript for at least 60 seconds during this run.
- **`slimemold cycle shutdown --force-unseen`:** same, but also ends sessions whose notice was never
  found in their transcript (for a shutdown nobody watches; records the wait time as `shown_for`).

With either flag, `cycle shutdown` polls `bellhop status` every 5 seconds (which starts Bellhop's
drainer for any queued message). Before closing a pane it guards `kill-pane` with `if-shell` on
`pane_pid`, then watches for hanging processes for 15 seconds. Output prints unsaved work (or
`none found`), unreadable places (`unread_places`), and one verdict per session:
`ended by force: its tmux pane was closed and every process noted in it is gone`, `ended by itself`,
`ended: every process noted in its pane is gone, though tmux did not confirm closing its pane`, or
`not ended:` (with the reason and next step). Sessions still running after an unforced shutdown
report `asked, still running`. Forced ends are recorded in `cycle.forced.json` (previous copy in
`cycle.forced.previous.json`, max 1 MiB) and alerted as
`slimemold-forced-<shutdown>-<session>-<history row>`; an interrupted end becomes `not observed`.

> [!CAUTION]
> Closing a pane cannot be undone. The running turn, unsaved memory state, in-flight git operation
> and pane scrollback are lost. Files already written in worktrees stay untouched. Run
> `slimemold cycle status` first.

Exit codes for `cycle shutdown`: `0` every recorded session has ended (or none was bound), `1`
failure reading config/policy/records, `2` refused (nothing sent), `3` not finished (check the lines
printed), `130` interrupted (`cycle.json` is saved; rerun to continue). Dead bindings whose process
exited appear under `Bindings whose process has ended` (`unmatched_live_binding` in `cycle status`).
During `slimemold restart`, an agent the clock restarted while waiting reports `already restarted`.

If you used `sudo slimemold-fleet stop` and left the clock loaded, you do not need to run
`cycle shutdown` by hand for agents on the recipient list: the clock runs the equivalent of
`cycle shutdown --wait 0` on every applied tick for up to 12 hours. It never forces a session closed.
Configured agents outside the recipient list are not asked by a shutdown request; stop those by hand
if needed.

## 5. Start everything again

First lift the pause using the same tool that set it:

- `sudo slimemold-fleet start` (prints `not paused` and exits 0 if already clear), or
- `sudo -u _watchdog /usr/local/libexec/watchdog/watchdog resume`, or
- `sudo rm /etc/slimemold/paused` (for the [Getting started](getting-started.md) setup).

Resuming does **not** replay wakes or restarts that were skipped during the pause. Check launcher
and Callboard logs for holds and retry only what you still want.

### After a manual `cycle shutdown`

Run `slimemold cycle start` right after lifting the pause (default wait 300 seconds; change with
`--wait SECONDS`):

```sh
slimemold cycle start
```

It reads `cycle.json` (and `cycle.waiting.json` if an earlier start left agents waiting for their
provider) and starts the recorded agents that are plainly not running (printing `starting`, then
`start requested`, `start failed` with Bellhop's reason, or `no clear reply`). Run it **alone**: send
no messages to those agents until it prints its last line, and avoid the window from 5 minutes before
to 45 minutes after a scheduled `launch` or `restart`, because two concurrent starters can open a
duplicate session. Afterwards, remember `slimemold sessions` shows one row per agent and plain
`tmux ls` only the default server: check duplicates on the binding's socket with
`tmux -S SOCKET list-panes -a` (keeping the bound pane).

Exit codes for `cycle start`: `0` all in scope are running (`cycle.json` becomes `cycle.done.json`),
`1` missing record or read failure, `2` refused (for example, still paused), `3` not finished, `130`
interrupted (rerun to continue).

**If an agent stays unclear** (still `starting` or `failed` in a way that might have left a session
behind), `cycle start` will not start it. First run `bellhop agents` and `slimemold sessions` to
see its state; if it still has a running session you can reach, attach with
`slimemold attach gardener` and close it cleanly.

<details>
<summary>Inspect Bellhop's binding directly (for maintainers)</summary>

Read Bellhop's binding read-only and verify its pane and process are gone before starting it by hand:

```sh
sqlite3 -readonly ~/.local/state/bellhop/bellhop.sqlite \
  "SELECT state, detail, session_id, tmux_target, pid, app_server_pid, process_started_at FROM bindings WHERE agent = 'gardener'"
tmux -S /path/from/tmux_target list-panes -a
ps -o pid=,lstart=,comm= -p 12345
```

Replace `/path/from/tmux_target` with the socket path and `12345` with the `pid` from the query
above. If both pane and process are gone, start it with:

```sh
bellhop launch gardener --from slimemold-clock --prompt "Start after the fleet shutdown. Consult your standing instructions."
```

Unlike `--start-prompt`, `--prompt` also delivers or queues the message if the agent is already
starting or live.

</details>

### After `slimemold-fleet stop` (automatic start)

When a shutdown was served from a pause marker request, the clock saved `cycle.requested.json` and
logged a `cycle-request` event (`ended`, `unfinished`, `busy-lock`, `refused`, `ignored`, or
`error`). If the request could not be noted in `cycle.requested.json`, the result includes
`start: "not noted: ..."`. Once you remove the marker with `sudo slimemold-fleet start`, the next
applied service tick starts the recorded agents that are plainly not running, without waiting for
them, and logs `cycle-start` (`requested`, `back`, `overdue`, `refused`, `failed`, `ignored`, or
`busy-lock` (a manual `cycle` command running concurrently is refused with `another cycle command
is running`); if a failed/refused note cannot be deleted, `reason` begins with `its note stays`).

On the supervised clock (`slimemold clock run --as-clock`), a lightweight `cycle-start` lane
(renamed `cycle-start-2` and so on if an existing `[[timed_jobs]]` entry already uses that name)
rechecks `cycle.requested.json` every 5 seconds once the initial tick has stamped `asked_at`,
without blocking ordinary clock work or running a second full tick. It records `clock-cycle-start`
in run history only when an event is emitted. Non-supervised installations running `slimemold tick
--as-clock --apply` on a fixed timer still recheck only on their next timer run.

To keep old records and rollbacks compatible, `cycle.requested.json` keeps its version 1 schema.
Observed live bindings from the current round are recorded in the private sidecar
`cycle.requested.seen.json` (keyed by cycle ID and `asked_at`) and removed with the note. If an
eligible agent reached a verified live binding in this round (from direct live observation, a
matching `starts/<agent>.json` record with `state: "live"`, or an unmanaged Codex confirmed exit
with a matching closed launch record) and its end is confirmed (by Bellhop's exit state or, when
Bellhop has no binding, a closed launch record with no open record for that agent), the automatic
start treats it as returned and since exited instead of not back or overdue, never retries it,
clears `cycle.requested.json`, moves `cycle.json` to `cycle.done.json` when no agent stays
unreturned or unclear (keeping `cycle.waiting.json` for held agents), and names it in the
completion report with `exited` and an unknown exit reason. Launch records alone, bare non-Codex
`process exited` bindings without verified live evidence, or `requested`/`announced`/`opening`/
`failed` start records do not count as returned. Verified returns followed by exit do not trigger
fault copies or retry advice; genuine failures and overdue starts still do.

While `cycle.requested.json` is pending, `slimemold attach` refuses only agents recorded in
`cycle.json` or `cycle.waiting.json` that are also allowed by `clock_recipients` (and fails closed
when the note or cycle records cannot be verified). Agents outside the pending cycle or excluded
from `clock_recipients` can still attach immediately.

A room alert that cannot be sent logs `cycle-start-report` on stderr. Running `slimemold cycle start`
by hand removes `cycle.requested.json` (and `cycle.requested.seen.json`) and takes over; deleting
`cycle.requested.json` calls off the automatic start.

## Where to go next

- [Day-to-day operation](day-to-day-operation.md): check, message, attach, fork, side-session and
  restart individual agents.
- [Schedules and the clock](schedules-and-the-clock.md): `wake`, `restart`, the recipient list,
  nudges, and running the clock as a service.
- [All guides](README.md): health, alerts and the rest of the user guides.
- [Commands](commands.md#cycle) and [Configuration files](configuration-files.md#pause-marker):
  options, exit codes and marker fields.
- [`slimemold-fleet` and the kill switch](../../watchdog/README.md#stop-and-start-the-fleet):
  installation, config and exit codes.
- [Health contract](../health-contract.md#pause-marker): marker JSON format and rules.
