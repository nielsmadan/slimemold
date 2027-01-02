# Alerts and the daily digest

> [!WARNING]
> Slime Mold is pre-alpha. It runs on one Mac today, and commands, files and formats change without
> notice. Follow this page to try it out, not to depend on it.

At the end of this page you have a working alert sender script, `alerts.toml` for failure notices,
`digest.toml` for one short daily digest, and a list of every other notice the clock can send. The
configuration files stay in `~/.config/slimemold/` and your sender script stays in
`~/first-fleet/bin/` until you remove them in [Undo](#undo). You run every command on this page
yourself; no agent runs them.

The first half is the shortest path to a working alert and daily digest. Details, edge cases, task
counts, copies for agents, leftover-session alerts, unreached direct messages and rollback rules are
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
  [Schedules and the clock](schedules-and-the-clock.md) and
  [Clock service internals](../clock-service.md)).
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
>   `text_job` results, `usage-report.json` summaries, and `dm-recovery` wakes (all described from the code and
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
COMMAND send <room> --from slimemold --key <key> [--markdown] --json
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
send.add_argument("--markdown", action="store_true")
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
or digest step. Run `slimemold digest` to preview the next daily digest without sending or storing
anything; `alerts.toml` has no standalone preview command.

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

The digest is one short message with six parts in order:

1. **Numbers:** tasks done since the last digest (and how many the operator asked for when
   `asked_field` and `asked_value` are set, and what the rest was for when `[kinds]` is set), plus
   up to 5 repositories with the most merged pull requests by the agents and their counts.
2. **Released**, if anything was: each repository with the versions released since the last digest.
3. **Major features delivered**, if any (from `text_job`).
4. **Major features likely to be picked up next** (from `text_job`).
5. **Decisions that hold up further development**, if any (from `text_job`).
6. **Usage** of the last closed day: tokens and list price in total and by group (`spore`, `leads`,
   `stewards` and any other group in `usage-report.json`).

No links and no task or pull request numbers are included. Set `markdown = true` to pass
`--markdown` to the alert command for rich Markdown headings and bold text (external names and
HTML/links/images in the job text are escaped or removed).

Preview the next digest at any time without sending or writing state:

```sh
slimemold digest
```

At the first `nudge --as-clock --apply` at or after `08:00`, the clock sends a digest like this:

```text
Slime Mold, Thursday 2026-12-31

Numbers
Tasks done: 4 (2 asked for by the operator)
Merged pull requests by the agents: 6
- widgets: 4
- gadgets: 2

Released
- gadgets: v1.4.0
- widgets: go/v0.2.0, rust-v0.2.1

Major features delivered
- Replaced the long daily digest with a short summary.

Major features likely to be picked up next
- Waiting pull-request notices.

Decisions that hold up further development
- None.

Usage (2026-12-30)
Total: 1.5M tokens, $12.34
- spore: 1.0M tokens, $8.00
- leads: 500.0k tokens, $4.34
```

If the clock was stopped at `08:00`, it sends the digest on its first run after coming back.

**If no digest arrives,** check that `digest.toml` has valid `room` and `at` keys, that
`digest.json` in `~/.local/state/slimemold/clock/` does not already record today's date in `"sent"`,
and that the clock policy is readable (no digest is sent when the policy cannot be read).

## 4. What else can be reported

Each item below is optional and uses the same alert sender or daily digest:

- **Copies for agents (`alert-copies.toml`):** sends a Callboard direct message from
  `slimemold-clock` to named agents for alerts about the clock and fleet itself; see
  [Copies for agents in full](#copies-for-agents-in-full).
- **Leftover sessions (`leftover-alerts.toml`):** alerts when a recorded launch outlives its end,
  loses its binding, or stays running six hours after a spore's task finished; see
  [Leftover sessions in full](#leftover-sessions-in-full).
- **Leftover-session coverage (`leftover-coverage-alerts.toml`):** sends one notice if leftover
  scans stay partial or unavailable for four hours; see
  [Leftover-session coverage in full](#leftover-session-coverage-in-full).
- **Unreached direct messages:** automatically wakes stopped agents on the recipient list whose
  Callboard direct messages never rang them, and records failures in the clock log; see
  [Unreached direct messages in full](#unreached-direct-messages-in-full).
- **Task counts in the digest (`[tasks]` or `digest-tasks.toml`):** counts tasks finished since
  the last digest and optionally how many matched `asked_field` / `asked_value`; see
  [Daily digest in full](#daily-digest-in-full).
- **Summary text in the digest (`text_job`):** inserts the newest successful shared result of a
  named job (cut at the last whole line within 2,000 characters with `…` if longer) as parts 3 to 5;
  see [Daily digest in full](#daily-digest-in-full).
- **Kinds of tasks in the digest (`[kinds]`):** breaks down the finished tasks the operator did not
  ask for, as sorted by `text_job`; see [Daily digest in full](#daily-digest-in-full).
- **Usage in the digest (`usage.toml`):** summarizes the last closed day's tokens and list price
  in total and by group; see [Usage and limits](usage-and-limits.md).
- **Merged pull requests in the digest (`poll.toml`):** counts merged pull requests by the agents
  from `pulls.json` for up to 5 repositories; see [GitHub poll](github-poll.md).
- **Releases in the digest (`poll.toml`):** lists what the watched repositories released, from
  `releases.json`; see [GitHub poll](github-poll.md#releases).
- **Forced session ends and idle side sessions:** forced ends during shutdown or restart and stuck
  idle side sessions raise alerts (see [Pausing and stopping](pausing-and-stopping.md)).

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
`~/first-fleet/alerts/alerts.jsonl` and `~/first-fleet/alerts/.lock`.

---

## In full

The rest of this page collects the complete rules from the implementation. For every flag and
config key across Slime Mold, see [Commands](commands.md) and
[Configuration files](configuration-files.md).

### Alert sender contract and failure handling

- **Invocation:** `[sender, "send", room, "--from", "slimemold", "--key", key, ("--markdown",) "--json"]`, message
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
    `unclear` notices are recorded only in the clock log.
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
  restart, with an unfinished earlier restart, or not running while recorded in an unfinished fleet
  start (or for any agent not running when `cycle.json` or `cycle.waiting.json` cannot be read).
  If the schedule cannot be read (`schedule-unreadable`), everyone is sent without a ring. If
  Bellhop cannot be asked (`bellhop-unavailable`), only the recipients that had to be checked and
  those with a pending restart are sent without a ring.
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
- A `finish_requested` spore whose processes still run becomes a `finished` finding 6 hours after
  acceptance (or after launch start / readiness deadline if dropped). Its alert names the spore,
  task, lead, and `slimemold spore close <finish receipt>` (see
  [Spores and levels](spores-and-levels.md)).
- Removing `leftover-alerts.toml` stops new alerts without forgetting keys. Older builds ignore both
  files (and report still-running `finish_requested` spores as `dispatch_exit_unverified`).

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
  clock log. No separate alert is sent.
- **Limits:** reads up to 4 pages within a 45-second budget per pass. An unavailable Callboard (or
  older Callboard without the command) stops further wakes in that pass and logs it without
  stopping the clock.
- **Rollback:** run the previous build with the same config and state (moving an installed
  `recipients.toml` back first). Keep `dm-recovery.json` so a later upgrade remembers recent
  attempts.

See [Schedules and the clock](schedules-and-the-clock.md#unread-messages).

### Daily digest in full

`digest.toml` keys (old keys `backlog`, `watch`, `next`, `rate_limit_sessions`, and inside
`[tasks]` or `digest-tasks.toml`, `plan_command`, `surplus_command`, `owner_field` and
`order_field`, are ignored with an `old-key-ignored` log event):

| Key | Needed | What it sets |
| --- | --- | --- |
| `room` | yes | Destination name (valid name) |
| `at` | yes | Local time `HH:MM` from which the digest may go out |
| `markdown` | no | Boolean (default `false`); when `true`, passes `--markdown` to the alert command and formats headings/bold text |
| `text_job` | no | Valid job name whose newest successful shared result since the last digest supplies parts 3 to 5 |
| `[tasks]` | no | Task-count table (`finished_command`, optional `asked_field` and `asked_value`) |
| `[kinds]` | no | Kinds of finished tasks, as `name = "Label"`, in the order shown; needs `text_job` and task counts |

**The six parts** (in order, in one message capped at 3,500 characters):

1. **Numbers:**
   - **Tasks done:** count of newly finished UIDs from `finished_command` since the last delivered
     digest. When both `asked_field` and `asked_value` are set, prints
     `N (M asked for by the operator)` for exact string matches in each row's `fields`; rows without the
     field count as unknown, and the parenthetical is omitted if none of the newly finished tasks has
     the field set. Prints `unavailable` when the task source fails or is unreadable.
   - **Merged pull requests by the agents:** counts PRs in `pulls.json` with `state == "merged"`
     and `merges_since < merged_at <= through`, where `through` is the earliest `read_at` across
     configured repositories present in `pulls.json` (so merges after the last poll carry into the
     next digest instead of being skipped; marks the line `(incomplete)` if any configured
     repository is missing, stale, or incomplete). Note: `pulls.json` records PRs authored by
     `settings.dev` within the last 14 days; no new GitHub query is made. Shows total count and up
     to 5 repositories with the most merges sorted by `(-count, name)`, using the short repository
     name unless two configured repositories share it (then `owner/repo`).
2. **Released:**
   - One line for each watched repository with the tags of the releases that the poll first saw since
     the last delivered digest, newest first. The section is left out when there are none, and
     without `poll.toml`.
   - Goes by the poll's saves in `releases.json`, not by the time of publishing, so a release
     between the last poll and the digest is in the next one, once.
   - Names the repositories whose releases were not read once since the last digest, or only says how
     many when there are more than 3. Prints
     `Released: unavailable` when `releases.json` is missing, unreadable or more than a day old; the
     next digest then covers the time since the last one that could tell.
3. **Major features delivered**, **4. Major features likely to be picked up next**, and
   **5. Decisions that hold up further development:**
   - Supplied by `text_job`'s newest terminal shared run (`item_key = ''`) in `dispatch.sqlite3`
     with `since < ended_at <= now`. If the sanitized text exceeds 2,000 characters (or makes the
     message exceed 3,500 characters), it is cut at the end of the last whole line that fits and
     ends with `…`.
   - If the run is missing, failed/forced/missed, unreadable, or empty (or if there is no room left
     in the 3,500-character message limit), the digest still goes out on time with one line
     explaining that the summary text is missing.
6. **Usage:**
   - Reads the saved report behind `slimemold usage report` for the last closed calendar day in
     `usage.toml`'s `zone`. Set `usage.toml`'s `at` earlier than `digest.toml`'s `at` so yesterday
     is refreshed before the digest runs; otherwise this section reports `missing (not refreshed
     yet)`.
   - Prints total tokens (`k`, `M`, `B` rounded to one decimal) and list price in USD (`unpriced`
     when tokens have no cost, `<$0.01` below one cent), followed by up to 10 groups sorted by
     highest cost then tokens (`unattributed` when `group` is `null`). Marks the heading
     `incomplete` when coverage is partial, attribution for that day is incomplete, or any row for
     that day has partial or missing cost.

**Formatting and escaping:** when `markdown = false` (default), headings and labels are plain text,
inline links and images keep only their label, and bare `http://`, `https://`, and `www.` addresses
are removed. When `markdown = true`, Slime Mold passes `--markdown` to the alert command, formats
headings with `#` / `##` and labels with `**bold**`, collapses whitespace and escapes `\`, `&`, `<`,
`>`, `*`, `_`, `[`, `]`, `(`, `)`, `` ` ``, `~`, `#`, `|`, and `!` in repository and group names,
drops code-fence lines, and escapes `&`, `<`, `>`, and `[` as `\[` in the job text so remaining link
forms are inert.

**Task counts (`[tasks]` or `digest-tasks.toml`):**

```toml
[tasks]
finished_command = ["/usr/local/bin/team-list", "completed"]
asked_field = "requested_by"
asked_value = "operator"
```

- `digest-tasks.toml` (same keys without `[tasks]`) is read only when `digest.toml` has no
  `[tasks]` table; if both exist, `digest-tasks.toml` is ignored and logged as
  `old-task-file-ignored`.
- `finished_command` runs directly as trusted code under the clock account with closed stdin, only
  `PATH`, `HOME` and `LANG`, a 5-second timeout, max 1 MiB stdout, max 5,000 rows, returning
  `{"schema_version": 1, "tasks": [...]}` where each item has string `uid`, `key`, `title` and
  `fields` object.
- `asked_field` and `asked_value` must be set together; without them, or when none of the newly
  finished tasks has `asked_field` set, the asked-for count is omitted.
- `digest-tasks.json` (max 64 MiB) stores SHA-256 digests of reported finished UIDs (`seen`, `batch`,
  `staged`). Legacy `surplus_seen` and `surplus_staged` keys are tolerated on load and omitted on
  save. `digest-tasks-day` reserves the day (`YYYY-MM-DD`) so removing and re-adding `digest.toml`
  cannot reuse the same day's key.

**Kinds of tasks (`[kinds]`):** shows what the finished tasks were for that the operator did not ask
for. You name the kinds, `text_job` sorts the tasks, and Slime Mold counts them. The example
`digest.toml` holds the settings as comments; remove the `# ` in front of them and set your own job,
command and kinds:

```toml
room = "digest"
at = "08:00"

# Break down the finished tasks nobody asked for. Needs task counts and a job that sorts them.
# text_job = "summary"
#
# [tasks]
# finished_command = ["/usr/local/bin/team-list", "completed"]
# asked_field = "requested_by"
# asked_value = "operator"
#
# [kinds]
# feature = "New features"
# repair = "Repairs"
# upkeep = "Upkeep"
```

The job gets its tasks from `slimemold digest --tasks`, which prints the key and title of each task to
sort. It ends its result with one fenced block with the info string `kinds`, one line for each task:
its `key` from `finished_command`, a space, and the name of a kind:

~~~text
Major features delivered
- Search finds archived notes.

```kinds
DEMO-12 feature
DEMO-15 upkeep
DEMO-16 upkeep
```
~~~

The digest then shows, below **Tasks done**, each kind with a count above zero:

```text
Tasks done: 5 (1 asked for by the operator)
What the other 4 were for:
- New features: 1
- Upkeep: 2
- not sorted: 1
```

- The counts cover the tasks this digest reports as done, without those asked for, and always add up
  to that number. When none was asked for, or that count is missing, they cover all of them and the
  heading is `What they were for:`. Lines for other tasks are
  ignored.
- `not sorted` counts tasks that the block does not name, names with an unknown kind, or names with
  two different kinds. A line that is not exactly a key and a kind is skipped.
- The block is taken out of the text before the 2,000-character cut, with or without `[kinds]`, so it
  never appears in the message. A block that is not closed runs to the end of the result. The whole
  result may be up to 512 KiB.
- Without `[kinds]`, without a block, after a failed run, or when the block sorts none of the tasks,
  there is no breakdown. It is also left out when the message with it would exceed 3,500 characters.
- At most 10 kinds. Names have no spaces; labels have at most 64 characters. `sync --rules-commit`
  refuses a faulty `[kinds]`. In a hand-written file the clock logs `kinds-ignored` and sends the
  digest without the breakdown.

**Previewing (`slimemold digest`):** prints the next digest to stdout without sending or writing any
state. If an undelivered digest is saved in `digest.json`, it prints that message; otherwise it
drafts a preview using `last_at` from `digest.json` (or 24 hours ago when absent) and does not
update `digest-tasks.json`.

**Saved digest and rollback:** before sending, the digest text, key and state are saved in
`digest.json` and retried unchanged until delivered, marked `send_uncertain` (which also counts as
reported), or marked `undeliverable`. `digest.json` adds optional top-level `last_at`, `merges_at` and `releases_at` (Unix epoch seconds of
the last delivered digest's draft time, poll `read_at` cutoff and last save of `releases.json`),
optional `pending.drafted_at`, `pending.merges_at` and `pending.releases_at`, and optional `pending.markdown` (omitted when `false`); older builds ignore
these extra keys and still read and deliver saved digests (including any legacy `follow_up` split
message) unchanged. An undelivered saved digest always goes out first, unchanged, and only one
digest is sent per day.
