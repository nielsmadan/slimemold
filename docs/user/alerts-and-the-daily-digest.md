# Alerts and the daily digest

> [!WARNING]
> Slime Mold is pre-alpha. It runs on one Mac today, and commands, files and formats change without
> notice. Follow this page to try it out, not to depend on it.

At the end of this page you have a working alert sender script, `alerts.toml` for failure notices,
`digest.toml` for one daily summary, and a list of every other notice the clock can send. The
configuration files stay in `~/.config/slimemold/` and your sender script stays in
`~/first-fleet/bin/` until you remove them in [Undo](#undo). You run every command on this page
yourself; no agent runs them.

The first half is the shortest path to a working alert and daily digest. Details, edge cases, task
lists, copies for agents, leftover-session alerts, unreached direct messages and rollback rules are
in [In full](#in-full).

1. [Send your first alert](#1-send-your-first-alert)
2. [See an alert arrive](#2-see-an-alert-arrive)
3. [Get one summary a day](#3-get-one-summary-a-day)
4. [What else can be reported](#4-what-else-can-be-reported)
5. [Undo](#undo)

**You need:**

- the setup from steps 1 to 6 of [Getting started](getting-started.md), with `~/first-fleet` in
  place and `slimemold` on your `PATH`;
- for automatic delivery: the clock running as a service (see
  [Schedules and the clock](schedules-and-the-clock.md) and [Clock service](../clock-service.md)).
  Interactive `slimemold nudge --apply` does **not** send alerts or
  the daily digest;
- either [stagedoor](https://github.com/nielsmadan/stagedoor) on the clock's `PATH`, or your own
  sender script set with `SLIMEMOLD_ALERT_COMMAND` (step 1 below).

If `~/.config/slimemold` belongs to a fleet you depend on rather than the Getting started example,
do not overwrite its `alerts.toml` or `digest.toml`: removing or changing them stops alerts or
changes where messages go immediately.

> [!NOTE]
> These parts were tried on macOS with Slime Mold `0.6.2+c0f6eb8c0251` in an empty throwaway home,
> using the file-writing sender script shown in step 1 (with `stagedoor` absent from `PATH`):
>
> - testing `alert-to-file` directly for a first send and a duplicate key;
> - running the alert step and the digest step on their own, against a made-up run history in the
>   throwaway home (no real account home was touched).
>
> These parts were **not** run:
>
> - `stagedoor` (it delivers to a real phone in a live setup);
> - `slimemold nudge --as-clock --apply` against a live LaunchAgent (it reads the OS account's
>   real home);
> - `alert-copies.toml` Callboard delivery, `leftover-alerts.toml`,
>   `leftover-coverage-alerts.toml`, `[tasks]` / `digest-tasks.toml` list commands,
>   `rate_limit_sessions`, and `dm-recovery` wakes (all described from the code and
>   [alerts.toml](configuration-files.md#alertstoml)).

## 1. Send your first alert

Alerting is off until `~/.config/slimemold/alerts.toml` exists. It holds one key:

```toml
room = "alerts"
```

Create it:

```sh
mkdir -p ~/.config/slimemold
cat <<'EOF' > ~/.config/slimemold/alerts.toml
room = "alerts"
EOF
```

`room` is the destination name (lowercase letters, digits, `-` and `_`). Without further settings,
the clock sends through `stagedoor` on its `PATH`.

If you do not have `stagedoor`, write your own sender script. Slime Mold calls it as:

```text
COMMAND send <room> --from slimemold --key <key> --json
```

The message text arrives on standard input. Your script must:

- treat a repeated `--key` as already delivered (deduplicate it);
- exit `0` and print `{"ok": true}` on standard output when the message is accepted;
- finish within 10 seconds (after 10 seconds Slime Mold kills its process group).

This script from [`examples/unattended/bin/alert-to-file`](../../examples/unattended/bin/alert-to-file)
writes each unique message as one JSON line to `~/first-fleet/alerts/<room>.jsonl`:

```python
#!/usr/bin/env python3
import argparse
import fcntl
import json
import re
import sys
from pathlib import Path

parser = argparse.ArgumentParser()
sub = parser.add_subparsers(dest="cmd", required=True)
send = sub.add_parser("send")
send.add_argument("room")
send.add_argument("--from", dest="sender", required=True)
send.add_argument("--key", required=True)
send.add_argument("--json", action="store_true")
args = parser.parse_args()

if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", args.room):
    print(json.dumps({"ok": False, "error": {"code": "invalid_room", "message": "invalid room"}}))
    sys.exit(2)

out_dir = Path.home() / "first-fleet/alerts"
out_dir.mkdir(parents=True, exist_ok=True)
log = out_dir / f"{args.room}.jsonl"
text = sys.stdin.read()
with (out_dir / ".lock").open("a+", encoding="utf-8") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    seen = (
        {json.loads(line)["key"] for line in log.read_text(encoding="utf-8").splitlines() if line}
        if log.exists()
        else set()
    )
    if args.key not in seen:
        with log.open("a", encoding="utf-8") as stream:
            stream.write(
                json.dumps({"room": args.room, "from": args.sender, "key": args.key, "text": text})
                + "\n"
            )
print(json.dumps({"ok": True}))
```

Copy it from the cloned repository into `~/first-fleet/bin/alert-to-file` and make it executable
(or save the block above to that path if you do not have `~/first-fleet/src`):

```sh
mkdir -p ~/first-fleet/bin
cp ~/first-fleet/src/examples/unattended/bin/alert-to-file ~/first-fleet/bin/alert-to-file
chmod 755 ~/first-fleet/bin/alert-to-file
```

Point Slime Mold to its absolute path (no `..`, not a shell command string):

- for the clock service: set `alert_command = "/absolute/path/to/alert-to-file"` in
  `/etc/slimemold/clock-service.toml` (Slime Mold exports it as `SLIMEMOLD_ALERT_COMMAND` in the
  generated plist, or you can set `SLIMEMOLD_ALERT_COMMAND` directly under `EnvironmentVariables`
  in a legacy LaunchAgent plist);
- for interactive `slimemold poll --apply` (if you later set up the GitHub poll): export
  `SLIMEMOLD_ALERT_COMMAND` in your shell.

Under the clock service, the script receives only `HOME`, `PATH` and `LANG` (`SLIMEMOLD_ALERT_COMMAND`
selects which executable to run, not an environment variable handed to the script). `HOME` is the OS
account's home directory, so edit `out_dir` inside the script if you want a different folder.

**If `SLIMEMOLD_ALERT_COMMAND` is relative or contains `..`,** Slime Mold refuses to run it and
leaves room notices pending without spending a retry.

## 2. See an alert arrive

Without the clock service, what you run here tests your sender script directly. The clock service
output shown after that is what arrives automatically once the clock runs as a service.

Test the sender script directly, including a repeated key:

```sh
printf 'gardener failed with exit 1\n' | \
  ~/first-fleet/bin/alert-to-file send alerts --from slimemold --key test-1 --json
printf 'gardener failed with exit 1\n' | \
  ~/first-fleet/bin/alert-to-file send alerts --from slimemold --key test-1 --json
cat ~/first-fleet/alerts/alerts.jsonl
```

```text
{"ok": true}
{"ok": true}
{"room": "alerts", "from": "slimemold", "key": "test-1", "text": "gardener failed with exit 1\n"}
```

Both calls printed `{"ok": true}`, and the file has only one line because the second call reused
`test-1`.

When the clock service runs `slimemold nudge --as-clock --apply`:

1. The **first** run after `alerts.toml` appears records the current end of run history in
   `alerts.json` (in `~/.local/state/slimemold/clock/`). Old run-history failures are never
   alerted, though subscription pacing alerts (for example an unknown figure) and scheduled job
   alerts can still go out on that first run.
2. Each later run sends up to **3** new alerts for failed service runs, unreadable history rows,
   forced session ends, stuck idle side sessions, subscription pacing alerts, leftover sessions, and
   scheduled job alerts.

A failed service run arrives like this:

```json
{"room": "alerts", "from": "slimemold", "key": "slimemold-run-run_2222222222222222", "text": "clock-tick failed with exit 1 at 2026-12-31 19:00 UTC: bellhop unreachable"}
```

An unreadable history row sends a similar alert under key `slimemold-history-row-<seq>` because a
failed run may be hidden behind it.

To preview team idleness without touching anything, run `slimemold nudge`. Interactive
`slimemold nudge --apply` (without `--as-clock`) checks team idleness only; it never runs the alert
or digest step. There is currently no standalone preview command for `alerts.toml` or `digest.toml`;
both run only when the clock service runs `nudge --as-clock --apply`.

**If no alert arrives after a real failure,** check that:

- `~/.config/slimemold/alerts.toml` exists and contains only `room = "..."`;
- the clock service is running (see [Health, history and the watchdog](health-history-and-the-watchdog.md));
- the failure came from a service run (`service: true`), not a manual `tick --apply`;
- the clock's stderr or supervisor log has no `alert` error event.

## 3. Get one summary a day

The daily digest is off until `~/.config/slimemold/digest.toml` exists:

```toml
room = "digest"
at = "08:00"
```

Create it:

```sh
cat <<'EOF' > ~/.config/slimemold/digest.toml
room = "digest"
at = "08:00"
EOF
```

`room` is the destination and `at` is the local time (`HH:MM`) from which the day's digest may go
out. It uses the same sender as alerts (`stagedoor` or `SLIMEMOLD_ALERT_COMMAND`) with key
`slimemold-digest-<YYYY-MM-DD>`.

To include a short "Next" note per agent, add a `[next]` table after the top-level keys:

```toml
room = "digest"
at = "08:00"

[next]
gardener = "~/first-fleet/work/memory/gardener.md"
```

Create `~/first-fleet/work/memory/gardener.md` with a `## Next` heading:

```sh
mkdir -p ~/first-fleet/work/memory
cat <<'EOF' > ~/first-fleet/work/memory/gardener.md
## Next
Check the raised beds.
EOF
```

At the first `nudge --as-clock --apply` at or after `08:00`, the clock writes a digest like this:

```json
{"room": "digest", "from": "slimemold", "key": "slimemold-digest-2026-12-31", "text": "Slime Mold, Thursday 2026-12-31\n\nNext:\ngardener: Check the raised beds."}
```

If the clock was stopped at `08:00`, it sends the digest on its first run after coming back. When
the waiting list makes the message too long for one 3,500-character message, the clock splits it
into two messages: `slimemold-digest-<date>` and `slimemold-digest-<date>-report`.

**If no digest arrives,** check that `digest.toml` has valid `room` and `at` keys, that
`digest.json` in `~/.local/state/slimemold/clock/` does not already record today's date in `"sent"`,
and that the clock policy is readable (no digest is sent when the policy cannot be read).

## 4. What else can be reported

Each item below is optional and uses the same alert sender or daily digest:

- **Copies for agents (`alert-copies.toml`):** sends a Callboard direct message from
  `slimemold-clock` to named agents for alerts about the clock and fleet itself; see
  [Copies for agents in full](#copies-for-agents-in-full).
- **Leftover sessions (`leftover-alerts.toml`):** alerts when a recorded launch outlives its end,
  loses its binding, or stays running six hours after a worker's task finished; see
  [Leftover sessions in full](#leftover-sessions-in-full).
- **Leftover-session coverage (`leftover-coverage-alerts.toml`):** sends one notice if leftover
  scans stay partial or unavailable for four hours; see
  [Leftover-session coverage in full](#leftover-session-coverage-in-full).
- **Unreached direct messages:** automatically wakes stopped agents on the recipient list whose
  Callboard direct messages never rang them, and logs failures in the daily digest; see
  [Unreached direct messages in full](#unreached-direct-messages-in-full).
- **Task lists in the digest (`[tasks]` or `digest-tasks.toml`):** adds recently closed tasks,
  surplus-started tasks, and the ordered plan from your own read-only JSON commands; see
  [Daily digest in full](#daily-digest-in-full).
- **Subscription pacing notices and unknown-figure alerts:** alerts when a subscription's usage
  figure stays unknown past `alert_after_minutes`, and notes outages in the digest; see
  [Usage and limits](usage-and-limits.md).
- **Pull requests, dependency updates, stale PRs, stalled tasks, and reviewed merges:** added to
  the digest automatically when the matching poll rules are enabled (see [All guides](README.md) and
  [GitHub poll](github-poll.md)).
- **Forced session ends and idle side sessions:** forced ends during shutdown or restart and stuck
  idle side sessions raise alerts, while ordinary ended or unclear idle side sessions appear only
  in the daily digest (see [Pausing and stopping](pausing-and-stopping.md)).
- **Last Claude turns that were rate-limited (`rate_limit_sessions`):** optionally lists named
  Claude agents whose last recorded turn hit a rate limit; see
  [Daily digest in full](#daily-digest-in-full).

For the example combining `alerts.toml`, `digest.toml`, `pace.toml`, `usage.toml`, the clock
service and the watchdog, see [`examples/unattended`](../../examples/unattended).

## Undo

Remove only the files you created on this page (leave anything else in `~/.config/slimemold/` and
`~/first-fleet/` untouched):

```sh
rm -f ~/.config/slimemold/alerts.toml ~/.config/slimemold/digest.toml
rm -f ~/first-fleet/bin/alert-to-file
```

If you also added `alert-copies.toml`, `leftover-alerts.toml`, or `leftover-coverage-alerts.toml`,
remove those files too.

On the next `nudge --as-clock --apply`:

- without `alerts.toml`, the clock deletes `alerts.json` (forgetting its position, so old failures
  are not sent if you turn alerts back on later);
- without `digest.toml`, the clock deletes `digest.json`.

If you used `[tasks]` or `digest-tasks.toml`, keep `digest-tasks.json` and `digest-tasks-day` in
`~/.local/state/slimemold/clock/` so a later re-enable neither repeats nor collides with earlier
keys. As an administrator (`sudo`), remove `alert_command` from `/etc/slimemold/clock-service.toml`
(or `SLIMEMOLD_ALERT_COMMAND` from a legacy plist) if you added it there. To remove your test files
(only if you created them yourself and they hold nothing else), delete
`~/first-fleet/alerts/alerts.jsonl`, `~/first-fleet/alerts/.lock`, and
`~/first-fleet/work/memory/gardener.md`.

---

## In full

The rest of this page collects the complete rules from the implementation. For every flag and
config key across Slime Mold, see [Commands](commands.md) and
[Configuration files](configuration-files.md).

### Alert sender contract and failure handling

- **Invocation:** `[sender, "send", room, "--from", "slimemold", "--key", key, "--json"]`, message
  text on stdin, `start_new_session=True`, no shell.
- **Timeout:** 10 seconds per send (`SEND_TIMEOUT = 10`, with a 2-second cleanup timeout). On
  timeout, Slime Mold sends `SIGKILL` to the sender's process group.
- **Batching:** up to 3 messages per `nudge --as-clock --apply` run (`BATCH = 3`), stopping early
  if the step budget runs out. Failed-run, forced-end, stuck idle-session and unreadable-row alerts
  go first; then subscription pacing alerts; then leftover-session alerts and coverage notices;
  then scheduled job alerts.
- **Success:** exit `0` and JSON object with `"ok": true` on stdout.
- **Permanent outcomes:** if the sender returns JSON with `"error": {"code": ..., "permanent": true, "message": ...}`,
  two codes are final:
  - `send_failed`: logged once as an `alert` event with status `undeliverable`, then skipped;
  - `send_uncertain`: logged once with status `uncertain` (the message may have arrived), then
    skipped.
- **Retryable failures:** every other failure (including unknown room, non-permanent `send_failed`,
  timeout, or invalid JSON) logs an `alert` error event on stderr and leaves the alert waiting for
  the next run under the same key. None of these change the exit status of `nudge`.
- **Shared transport:** failed-run, subscription, leftover, coverage, job and poll room alerts, as
  well as the daily digest, all share `SLIMEMOLD_ALERT_COMMAND` (or `stagedoor`).
- **Invalid path:** `SLIMEMOLD_ALERT_COMMAND` must be an absolute path without `..` or null bytes.
  An invalid path leaves room notices pending without spending a retry; `poll --apply` reports
  `send-blocked` and exits `1` (still sending Callboard DMs).
- **Locking and state:** only one run sends alerts at a time (`alerts.lock` in
  `~/.local/state/slimemold/clock/`). Position is saved in `alerts.json` as `{"after": <seq>}`.
- **Damaged `alerts.json`:** if the file is not valid JSON or `after` is not an integer, the clock
  sends one alert under key `slimemold-alerts-reset-<hash>` warning that failures from just before
  may be missing, then resets `alerts.json` to the latest history row. If the send fails, the file
  stays untouched so the next run retries under the same key. An I/O error logs an error event and
  leaves the file alone.
- **Forced ends and idle side sessions:**
  - `cycle-forced` events produce key `slimemold-forced-<cycle>-<session>-<seq>`, naming the agent,
    short session ID, whether it happened during `shutdown` or `restart`, rung (`confirmed` or
    `unseen`), notice duration, and unsaved worktree lines.
  - `attached-idle` events with status `stuck` produce `slimemold-attached-idle-stuck-<id>-<seq>`,
    and `ledger-unreadable` produces `slimemold-attached-idle-ledger-<seq>`. Ordinary `ended` and
    `unclear` notices go only into the daily digest.
  - Unreadable forced-end or idle-session history rows fall back to `slimemold-history-row-<seq>`.
- **Why `alerts.toml` is separate:** keeping it out of `config.toml` lets an older build (which
  rejects unknown keys in `config.toml`) keep working after a rollback. Older builds ignore
  `SLIMEMOLD_ALERT_COMMAND` and still call `stagedoor`, so verify destinations before rolling back.
- **Dead clock:** a clock that is not running sends no alerts; see
  [Health, history and the watchdog](health-history-and-the-watchdog.md).

See [Configuration files](configuration-files.md#alertstoml).

### Copies for agents in full

Create `~/.config/slimemold/alert-copies.toml` (or install it from the definitions repository; see
[Configuration files](configuration-files.md#how-rules-and-slimemold-rules-work)):

```toml
agents = ["gardener"]
```

Each named agent receives a Callboard direct message from `slimemold-clock` containing the alert
text and key.

- **What is copied:** failed clock runs, unreadable history rows, forced session ends, stuck idle
  side sessions, unreadable idle-session state, leftover sessions and their coverage notices, a
  fleet start that did not bring every agent back, and the poll failing to reach GitHub.
- **What is not copied:** pull requests waiting for you, the daily digest, ordinary ended/unclear
  idle side-session notices, successful fleet starts, and deploy watchdog alerts (the watchdog uses
  its own command).
- **Additive only:** without `alert-copies.toml` or with `agents = []`, Callboard is not called. An
  alert whose room is not configured (`alerts.toml`, or `alerts_room` for poll outages) is not
  copied either. `sync` warns if the file is unreadable or names an agent not on the recipient list.
- **Timing and budget:** copies run last, after history writes and room sends (on
  `nudge --as-clock --apply`, `tick --as-clock --apply`, and `poll --apply`). The clock starts no
  new copy after 20 seconds total, and each Callboard call has up to 12 seconds. When time runs out,
  it emits `alert-copy` with status `out-of-time` and `waiting`.
- **When the room is down:** every waiting room alert is still copied. Leftover scans run only
  after `alerts.json` has been initialized, when starts are allowed, and when failed-run, history,
  forced-end, idle-session and pacing alerts leave at least one of the 3 slots free.
- **Deduplication and retention:** keys are recorded in `alert-copies.json` (protected by
  `alert-copies.lock`) before sending and remembered for 90 days. A timeout or lost reply is **not**
  retried (`error`). A plain refusal (`refused`) removes the note; it goes out later only if the
  room alert still waits. A damaged `alert-copies.json` stops copies and leaves the file for repair.
- **Rate limit:** at most **6 copies per agent in any 6 hours**. The sixth warns that further alerts
  go to the room only until the window expires; extra ones log `limit`.
- **Who may receive one:** the agent must be on the recipient list (and administrator's list if
  present); otherwise it logs `recipient-removed`. Nothing is sent while paused (`paused`) or if the
  policy, sync config, or recipient list cannot be read. An interactive `poll --apply` sends copies
  as you (not as the clock) using the recipient list alone.
- **Sent without a ring (`--no-ping`):** for an agent waiting for its provider, near its scheduled
  restart, with an unfinished earlier restart, or not running during an unfinished fleet start, and
  for everyone when the schedule cannot be read (`schedule-unreadable`) or Bellhop cannot be asked
  (`bellhop-unavailable`).
- **Callboard or Bellhop down:** Callboard down logs an error event while the room still receives
  the alert. Bellhop down stores the copy without ringing (`not-woken`); recovery of direct messages
  can wake the agent later.
- **Rolling back:** older builds ignore `alert-copies.toml`, `alert-copies.json` and
  `alert-copies.lock`, and room alerts continue. However, an older build's rules install refuses a
  commit containing `alert-copies.toml` (`refused rules entry`) or a manifest listing it
  (`unknown managed files in manifest`). Remove it from the repo and beside the sync config and sync
  once before rolling back so it reports `alert-copies.toml: forgotten`.

See [Configuration files](configuration-files.md#alert-copiestoml).

### Leftover sessions in full

Create `~/.config/slimemold/leftover-alerts.toml`:

```toml
enabled = true
```

- Uses the same room and 3-message budget after failed-run, history and pacing alerts.
- Gives the inventory reader up to 5 seconds (`SCAN_TIMEOUT = 5`) inside the alert step budget.
- Rechecks the pause policy before each send and sends nothing for a `partial` or `unavailable`
  inventory.
- Runs after `nudge`'s `run-finish` record is written; a scan failure is only logged, so a nudge
  exiting `0` does not prove a scan ran.
- Stores handled keys (`slimemold-leftover-<sha256>`) in `leftover-alerts.json`, capped at 4,096
  keys (`MAX_KEYS = 4096`). A damaged or full state file withholds new leftover alerts without
  blocking failed-run alerts.
- Each launch has one key even if its reason changes (`duplicate`, `unbound`, `ended`, `finished`).
- A `finish_requested` worker whose processes still run becomes a `finished` finding 6 hours after
  acceptance (or after launch start / readiness deadline if dropped). Its alert names the worker,
  task, lead, and `slimemold spore close <finish receipt>` (see
  [Spores and levels](spores-and-levels.md)).
- Removing `leftover-alerts.toml` stops new alerts without forgetting keys. Older builds ignore both
  files (and report still-running `finish_requested` workers as `dispatch_exit_unverified`).

See [Configuration files](configuration-files.md#leftover-alertstoml).

### Leftover-session coverage in full

When `leftover-alerts.toml` is enabled, create `~/.config/slimemold/leftover-coverage-alerts.toml`:

```toml
enabled = true
```

- Tracks consecutive `partial` or `unavailable` inventories (including scanner timeouts or errors).
- Sends one notice under key `slimemold-leftover-coverage-<id>` after 4 hours (`INCOMPLETE_FOR`),
  naming the latest status and issue codes (not individual leftovers).
- A skipped scan is not an observation: a gap longer than 15 minutes (`3 × 300s`) or a clock moving
  backward restarts the 4-hour timer on the next incomplete scan without changing the retry key or
  rearming a settled notice.
- Only a complete inventory clears `leftover-coverage-alerts.json` and rearms the notice.
- Uses the same room, lock, batch and pause recheck. A damaged state file withholds coverage notices
  without blocking individual leftover alerts. Older builds ignore both files.

See [Configuration files](configuration-files.md#leftover-coverage-alertstoml).

### Unreached direct messages in full

On each `nudge --as-clock --apply` run, the clock checks Callboard for direct messages from the last
24 hours whose ring never reached the recipient (even without `[nudge]` or `poll.toml`).

- **Eligibility:** configured permanent agents on both the recipient list and the administrator's
  list, where Callboard routes the handle to that agent and Bellhop shows it is stopped. Rechecks
  the message, route, away status, binding, both lists, pause marker and restart window (a pending
  restart with a recorded old session holds a wake even outside its window). Agents waiting for
  their provider, agents whose last launch failed before readiness, messages sent with `--no-ping`,
  and messages held because the agent was away are excluded.
- **How it wakes:** runs `bellhop send --wake` with a pointer (`callboard read <id>`), never the
  original text. Multiple waiting messages share one wake.
- **No retries:** records IDs in `dm-recovery.json` (capped at 4,096 entries) before asking Bellhop,
  so a failed start, lost reply or crash never retries. Refusals and unknown replies appear in the
  clock log and (if enabled) the daily digest. No separate alert is sent.
- **Limits:** reads up to 4 pages within a 45-second budget per pass. An unavailable Callboard (or
  older Callboard without the command) stops further wakes in that pass and logs it without
  stopping the clock.
- **Rollback:** run the previous build with the same config and state (moving an installed
  `recipients.toml` back first). Keep `dm-recovery.json` so a later upgrade remembers recent
  attempts.

See [Schedules and the clock](schedules-and-the-clock.md#unread-messages).

### Daily digest in full

`digest.toml` keys (only these are accepted; `backlog` and `watch` are ignored with an
`old-key-ignored` log event):

| Key | Needed | What it sets |
| --- | --- | --- |
| `room` | yes | Destination name (valid name) |
| `at` | yes | Local time `HH:MM` from which the digest may go out |
| `[next]` | no | Map of agent name to markdown notes path (absolute or `~/...`) |
| `rate_limit_sessions` | no | Up to 50 distinct agent names (placed before table headers) |
| `[tasks]` | no | Task-list command table (`finished_command`, `plan_command`, `owner_field`, `order_field`, optional `surplus_command`) |

**The eleven sections** (in order; each has its own share so one long part cannot crowd out the
rest, staying within 3,500 characters per message, 200 characters per line):

1. **What waits for you** (while `poll.toml` exists; lines read
   `- 3 days: owner/project#12 Add the list https://github.com/owner/project/pull/12`; bot PRs
   summarized as `2 updates by dependabot` or `3 updates: 2 by dependabot, 1 by renovate`; empty
   complete list reads `Nothing is waiting for you.`; links over 150 chars dropped; snoozed items
   summarized as `2 snoozed: owner/project#12, P-12`).
2. **Which tasks were closed** (from `[tasks]` or `digest-tasks.toml`; 700-char base share).
3. **Tasks started because of a surplus** (optional `surplus_command`; heading
   `Tasks started because of a surplus:`, omitted when empty; 300-char base share).
4. **The plan** (open tasks sorted by `order_field` ascending, then key number, e.g.
   `- P-35 Fix the timer (ann)` and `and N more`; 1,000-char base share).
5. **What comes next** (text under `## Next` in each `[next]` file up to 400 chars; fences respected;
   fallback lines for nothing written yet or unreadable notes; 1,200-char base share).
6. **Dependency updates waiting** (while `updates.toml` exists; max 2 updates per line, 80 chars per
   line, flags repos older than 26 hours or incomplete; 250-char base share).
7. **Open without progress** (stale/parked PRs and overdue stalled tasks; 300-char total share; when
   both are present, PRs get 165 chars including the heading and stalled tasks get the remaining
   135).
8. **Merged without review by the maintainer** (when reviewed merge summaries are enabled, e.g.
   `project: #129, #131`; 450-char share plus leftover space up to 3,500 after rate-limit lines).
9. **Direct-message wake problems** (failed or unknown `dm-recovery` wakes within retention;
   250-char base share).
10. **Idle side sessions and forks** (ended, stuck, or unclear since last delivered digest; 700-char
    base share).
11. **Last Claude turns that were rate-limited** (optional `rate_limit_sessions = ["sample"]`; up
    to 250 chars from remaining space, dropped first on a full day).

When a provider outage is active, an outage summary line (400-char share) is also included. When
"What waits for you" would shrink the rest below 60% of its shares, the clock sends two messages:
`slimemold-digest-<date>` (waiting list) and `slimemold-digest-<date>-report` (the rest).

**Task lists (`[tasks]` or `digest-tasks.toml`):**

```toml
[tasks]
finished_command = ["/usr/local/bin/team-list", "completed"]
plan_command = ["/usr/local/bin/team-list", "planned"]
surplus_command = ["/usr/local/bin/team-list", "surplus"]
owner_field = "assignee"
order_field = "rank"
```

- `digest-tasks.toml` (same keys without `[tasks]`) is read only when `digest.toml` has no
  `[tasks]` table; if both exist, `digest-tasks.toml` is ignored and logged as
  `old-task-file-ignored`.
- Each command runs directly as trusted code under the clock account with closed stdin, only
  `PATH`, `HOME` and `LANG`, a 5-second timeout (adding up to 10 seconds to a nudge, or 15 with
  `surplus_command`), max 1 MiB stdout, max 5,000 rows, returning `{"schema_version": 1, "tasks": [...]}`
  where each item has string `uid`, `key` (`[A-Z][A-Z0-9]{0,15}-[0-9]{1,10}`), `title` (cleaned, max
  140 chars), `fields` object, and optional `updated`. Owners match `[a-z][a-z0-9_-]{0,23}`.
- Failure or limit overrun prints "The task lists could not be read, so what was finished and the
  plan are missing." and still sends the other sections.
- `digest-tasks.json` (max 64 MiB) stores SHA-256 digests of reported finished UIDs (and optional
  `surplus_seen` / `surplus_staged`, which are capped at 5,000 entries). `digest-tasks-day` reserves
  the day (`YYYY-MM-DD`) so removing and re-adding `digest.toml` cannot reuse the same day's key.
  If `digest-tasks-day` is damaged, saved messages can still go out, but no new digest is built until
  it is restored (logging `task-memory-unreadable` if unreadable after a saved batch). Keep both
  files on backup; if `digest-tasks.json` is lost, restore
  `{"seen":[],"batch":null,"staged":[]}` (earlier finished tasks may reappear).

**`rate_limit_sessions` caveat:** uses Hooklinesinker status records (requires `hooklinesinker` on
the clock's `PATH`). Bellhop's agent inventory can also read `session_index.jsonl` in Codex homes
for untitled sessions, even when only Claude agents are named; leave `rate_limit_sessions` unset
unless those reads are permitted.

**Saved digest and rollback:** before sending, the digest text, key and state are saved in
`digest.json` and retried unchanged until delivered, marked `send_uncertain` (which also counts as
reported), or marked `undeliverable`. The day a digest finally goes through counts as that day's
digest (a late-morning delivery is not followed by a second at `at`). Let a split two-message digest
finish sending before rolling back, and remove `rate_limit_sessions` or `surplus_command` before
rolling back to a build that predates them.

**Moving `digest-tasks.toml` into `rules/digest.toml`:**

1. Deploy a build that accepts `rules/digest.toml`.
2. Commit as `rules/digest.toml` the `digest.toml` in use, followed by a `[tasks]` header and the
   lines of `digest-tasks.toml`.
3. Run `slimemold sync --rules-commit FULL_COMMIT_ID`. It refuses with
   `digest.toml: unmanaged file differs`; verify no other file is named.
4. Run it again with `--overwrite-rules` (which applies to every file in the set).
5. Once a digest has gone out, delete `digest-tasks.toml`.

To undo the move by committing a `digest.toml` without `[tasks]`, restore `digest-tasks.toml`
first. Keep `digest-tasks.json` and `digest-tasks-day` in place. For rolling back past an installed
`digest.toml`, see
[Updating and rolling back](updating-and-rolling-back.md#rolling-back-past-digesttoml).
