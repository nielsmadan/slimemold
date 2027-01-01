# Jobs, triggers and watches

> [!WARNING]
> Slime Mold is pre-alpha. It runs on one Mac today, and commands, files and formats change without
> notice. Follow this page to try it out, not to depend on it.

At the end of this page you know when to use a schedule, a job, a trigger or a watch. You have a
weekly job (`plant-count`) that you ran once by hand and previewed for the clock, a trigger job
(`note-triage`) whose small check script returns JSON items (and stays silent on `[]` and logs errors
on failure), and a `watches.toml` setup with the commands an agent uses to register and cancel a
one-shot watch. The files you create in `~/first-fleet` and `~/.config/slimemold` stay in place
until you remove them in [Undo](#undo).

The first half answers four questions with only what you need the first time. Everything else is in
[In full](#in-full) below.

1. [Which one do I need?](#1-which-one-do-i-need)
2. [The same work every week](#2-the-same-work-every-week)
3. [When something new turns up](#3-when-something-new-turns-up)
4. [Once an event has happened](#4-once-an-event-has-happened)

Each command says whether **you** run it from your terminal or **an agent** runs it inside its own
session.

**You need:**

- the setup from steps 1 to 6 of [Getting started](getting-started.md), with `~/first-fleet` in
  place, `slimemold` on your `PATH`, and `/etc/slimemold/clock.toml` created (and `gardener` started
  as in step 7 for step 4);
- room on your Claude subscription for one short `haiku` job session in step 2;
- for step 4, a recipient list that includes `gardener` (either `rules/recipients.toml` from
  [Schedules and the clock](schedules-and-the-clock.md#2-set-the-recipient-list) or
  `clock_recipients = ["gardener"]` in `~/.config/slimemold/config.toml`).

If `~/.config/slimemold` belongs to a fleet you depend on rather than the Getting started example,
do not follow these steps there: `slimemold job run` starts a real job session and writes to its
`dispatch.sqlite3`, and `slimemold tick --apply` acts on every due schedule, job and watch in that
home.

> [!NOTE]
> The commands with output on this page were run on macOS with Slime Mold `0.6.2+c0f6eb8c0251`,
> Bellhop `0.7.0`, Callboard `0.8.0` and Hooklinesinker `1.10.0` in an empty throwaway home.
> These parts were **not** run and are described from the code:
>
> - trigger jobs firing a real job session through `slimemold tick --apply`, `at_once` concurrent item
>   runs (only empty `at_once` manual `job run` was run), and `after_job` batching;
> - `slimemold job run plant-count` in the second reader pass (run once by the author);
> - `slimemold job run --as-clock`, time-limit warnings, forced ends, start retries and
>   `alerts.toml` delivery;
> - `pr-merged` and `release-published` watches (require `slimemold poll --apply` with a GitHub
>   read token), watch expiry and error verdicts, `unconfirmed` and `failed` delivery receipts, and
>   agent programs other than Claude Code.

## 1. Which one do I need?

A **schedule** starts, restarts or keeps a permanent agent running at set times (see
[Schedules and the clock](schedules-and-the-clock.md)). A **job** starts a short-lived agent session
(on a model chosen by level; see [Spores and levels](spores-and-levels.md)) for one self-contained
task, waits for its result file and closes it. A **watch** is a temporary one-shot check registered
by a named agent that sends that agent one Bellhop notice when a built-in condition matches, expires
or fails.

| You want… | Use | Example |
| --- | --- | --- |
| the same permanent agent awake or restarted at a fixed time | **schedule** (`agent.toml`) | wake `gardener` at `09:00` on weekdays |
| a fresh job session to do the same task on a timetable | **job** (`cron`) | count rows in `plants.csv` every Monday at `09:00` |
| a fresh job session only when a check script finds new items | **job with a trigger** (`[trigger]`) | summarize each new `.txt` file dropped into `work/inbox/` |
| a named agent woken once when a pull request merges, a release publishes or an installed tool reaches a version | **watch** (`slimemold watch add`) | wake `gardener` when `widget` reports version `1.2.3` |

## 2. The same work every week

Job definitions live under `jobs/` inside `agents_dir` (`~/first-fleet/definitions/jobs/`). Every
job needs:

- a shared role file, `jobs/AGENTS.md` (required whenever `jobs/` exists);
- a folder named after the job (lowercase, up to 60 characters);
- `job.toml` and `brief.md` inside that folder.

### Create the smallest job

**You** create the three files:

```sh
mkdir -p ~/first-fleet/definitions/jobs/plant-count
cat <<'EOF' > ~/first-fleet/definitions/jobs/AGENTS.md
You are the agent running a job. Do that one job, file its result and end your turn.

1. Run `callboard join HANDLE` with the handle you were given, then end your turn.
2. A startup check arrives as a message. Run `slimemold spore answer ATTEMPT CHALLENGE` with its
   values. If it answers `ready`, go on with step 3. Otherwise end your turn until you are told that
   the check is done.
3. Do the task in your brief. Write your result to a regular UTF-8 file outside any git checkout
   (for example under `${TMPDIR:-/tmp}`), and run `slimemold job finish --result FILE`. If the task fails,
   write what went wrong to that file and run `slimemold job finish --result FILE --failed`.
EOF
cat <<'EOF' > ~/first-fleet/definitions/jobs/plant-count/job.toml
level = "low"
project = "garden"
limit = 10
cron = "0 9 * * 1"
EOF
cat <<'EOF' > ~/first-fleet/definitions/jobs/plant-count/brief.md
Count the data rows in `plants.csv` (excluding the header line) and write one line with the count
and the plant names, sorted alphabetically.
EOF
```

`level` picks a model from `spores/levels.toml`, `project` names the project (and selects a sandbox
repository if configured), `limit` is the time limit in minutes after startup readiness, and `cron`
is a five-field local-time schedule (`0 9 * * 1` means Mondays at `09:00`). You do not need to run
`slimemold sync` for jobs: `slimemold job` and `slimemold tick` read `definitions/jobs/` directly.

**You** check that Slime Mold accepts the job:

```sh
slimemold job list
slimemold job show plant-count
```

```text
NAME         STATUS  SCHEDULE        NEXT              ACTIVE  LAST  DETAIL
plant-count  ok      cron 0 9 * * 1  2027-01-04 09:00  -       -     low / garden
```

```text
Job:      plant-count
Status:   ok
Level:    low (normal)
Project:  garden
Limit:    10m
Cron:     0 9 * * 1
Next:     2027-01-04 09:00
Runs:     none
```

**If a job definition has an error,** `slimemold job list` prints `error` in `STATUS` and the
reason in `DETAIL` (for example `bad-job  error  -  -  -  -  job.toml must configure cron, trigger, or both`), without blocking other jobs.

### Run it once by hand

**You** start one run from your terminal and wait for it to finish (about two minutes):

```sh
slimemold job run plant-count
```

```text
Job plant-count succeeded (run e63dac5cc01c4d0ea24ef53a74841de3): result ~/.local/state/slimemold/clock/jobs/plant-count/results/e63dac5cc01c4d0ea24ef53a74841de3.md
```

(If the run fails to start before the job session joins Callboard, it prints `Job plant-count failed (run ...): start failed on try 1 (no verified join by deadline); start deadline elapsed` and exits `1`.)

Behind the scenes, Slime Mold dispatches a job session under `job-plant-count`, starts it, waits for
its startup check, sends it `brief.md` with instructions to run `slimemold job finish --result FILE`,
saves the result file under `~/.local/state/slimemold/clock/jobs/plant-count/results/`, and closes
the job session. **The job session** is the only one allowed to run `slimemold job finish`.

### Look at the result

**You** inspect the run history and the stored result text (pass the 32-character hex run ID shown
above):

```sh
slimemold job show plant-count
slimemold job show RUN_ID
```

```text
Runs:
RUN_ID                            SOURCE  STATE      ITEM  STARTED           ENDED             DETAIL
e63dac5cc01c4d0ea24ef53a74841de3  manual  succeeded  -     2026-12-31 21:22  2026-12-31 21:24  ~/.local/state/slimemold/clock/jobs/plant-count/results/e63dac5cc01c4d0ea24ef53a74841de3.md
```

```text
Run:      e63dac5cc01c4d0ea24ef53a74841de3   Job: plant-count   Source: manual   State: succeeded
Result:   ~/.local/state/slimemold/clock/jobs/plant-count/results/e63dac5cc01c4d0ea24ef53a74841de3.md
Attempts: try 1: 9c91a9007b4b4ffa86271a6fe21426cc profile=claude-low harness=claude

6 plants: broad bean, carrot, courgette, leek, pea, pumpkin
```

(Output shortened; `job show RUN_ID` prints each field on its own line plus `Limit`, `Created`,
`Started` and `Ended`.) `job show plant-count` lists recent runs without loading full result text.

### Preview its weekly slot

To verify when the clock would start `plant-count` without starting anything, **you** temporarily
set `cron` to the current minute and run `slimemold tick` (preview, no `--apply`):

```sh
cat <<EOF > ~/first-fleet/definitions/jobs/plant-count/job.toml
level = "low"
project = "garden"
limit = 10
cron = "$(date '+%M %H * * *')"
EOF
slimemold tick
```

```text
{"event": "tick", "apply": false, "due": 0, "errors": 0, "at": 1798747929}
{"event": "job-schedule", "status": "planned", "job": "plant-count", "slot_minute": 29979132, "at": 1798747929}
```

`"due": 0` counts only agent `wake` and `restart` slots from `jobs.schedule` (assuming you are not
within 5 minutes of `gardener`'s `09:00` `wake` slot). Job slots appear on their own lines as
`"event": "job-schedule", "status": "planned"`. Restore the weekly schedule when you are done:

```sh
cat <<'EOF' > ~/first-fleet/definitions/jobs/plant-count/job.toml
level = "low"
project = "garden"
limit = 10
cron = "0 9 * * 1"
EOF
```

Under normal operation, the clock service runs `slimemold tick --as-clock --apply` every five
minutes and starts a detached watcher for each due slot.

## 3. When something new turns up

A trigger job runs a check command every `every` minutes. The command prints a JSON array of objects,
each with a unique non-empty printable string `"id"`. Only items not already handed over start a
run.

### Write a small trigger check and job

**You** create an empty inbox folder, a 10-line Python check script (standard library only), and a
job `note-triage`:

```sh
mkdir -p ~/first-fleet/work/inbox ~/first-fleet/definitions/jobs/note-triage
cat <<'EOF' > ~/first-fleet/check-inbox.py
import json
from pathlib import Path

inbox = Path(__file__).resolve().parent / "work" / "inbox"
items = [
    {"id": p.name, "path": str(p)}
    for p in sorted(inbox.glob("*.txt"))
    if p.is_file()
]
print(json.dumps(items))
EOF
cat <<EOF > ~/first-fleet/definitions/jobs/note-triage/job.toml
level = "low"
project = "garden"
limit = 10

[trigger]
command = ["python3", "$HOME/first-fleet/check-inbox.py"]
every = 1
EOF
cat <<'EOF' > ~/first-fleet/definitions/jobs/note-triage/brief.md
Read the trigger input file, summarize each note listed in it, and write a one-line summary per note.
EOF
```

The script resolves `work/inbox` relative to its own file location, because the clock runs trigger
commands with a minimal environment (`PATH`, `HOME` and `LANG` only), closed stdin, a 30-second
timeout and a 1 MiB output cap. `command` is an argv list run without a shell; the unquoted `EOF`
heredoc above lets your shell expand `$HOME` into an absolute path in `job.toml`.

### Preview and run when nothing is new

**You** check the job list, preview the tick, and apply it with an empty inbox:

```sh
slimemold job list
slimemold tick
slimemold tick --apply
```

```text
NAME         STATUS  SCHEDULE        NEXT              ACTIVE  LAST  DETAIL
note-triage  ok      trigger/1m      -                 -       -     low / garden
plant-count  ok      cron 0 9 * * 1  2027-01-04 09:00  -       -     low / garden
{"event": "tick", "apply": false, "due": 0, "errors": 0, "at": 1798747939}
{"event": "job-trigger", "status": "due", "job": "note-triage", "at": 1798747939}
{"event": "tick", "apply": true, "due": 0, "errors": 0, "at": 1798747940}
```

When `check-inbox.py` prints `[]`, nothing starts and no run is recorded (`slimemold job show
note-triage` still prints `Runs: none`). Running `slimemold tick --apply` again before `every`
minutes pass does not run the check script again.

### When the check fails

**If a trigger command exits non-zero, times out, or prints invalid JSON,** `slimemold tick --apply`
still finishes with `"errors": 0` on the `tick` line, and writes a `job-trigger` error event on the
next line. Use a separate job name (like `broken-trigger` below) to test this right away, because
`note-triage` will not poll again until `every` minutes pass. For example, a check exiting `2`
with `inbox directory missing` on stderr prints:

```text
{"event": "tick", "apply": true, "due": 0, "errors": 0, "at": 1798747941}
{"event": "job-trigger", "status": "error", "job": "broken-trigger", "reason": "trigger exited with status 2: inbox directory missing", "at": 1798747941}
```

The error is also recorded in `slimemold log --json` as `"action": "job-trigger-error"` and sent
once per distinct error through `alerts.toml` if configured (see
[Alerts and the daily digest](alerts-and-the-daily-digest.md)). `slimemold job list` shows
`trigger-error` in `STATUS` and the reason in `DETAIL` until the next successful check.

### Running a trigger job by hand

How `slimemold job run` behaves on a trigger job depends on `at_once`:

- **Without `at_once`** (like `note-triage` above): `slimemold job run note-triage` does **not** run
  the trigger command. It starts a manual run right away with no trigger input file. Use
  `slimemold tick --apply` to test the trigger command.
- **With `at_once`** (one run per item; see [One run per item (`at_once`)](#one-run-per-item-at_once)):
  `slimemold job run` polls the trigger command itself. When there are no new items it exits `2`:

  ```text
  Job note-triage skipped (run d11e2704fea04f299e1e4966b1e1e9b7): no new trigger items
  ```

## 4. Once an event has happened

A watch is a temporary one-shot check for a built-in condition (`pr-merged`, `release-published` or
`installed-version`). When the condition matches, expires or hits too many check errors,
`slimemold tick --apply` sends one Bellhop notice to the agent that registered the watch.

Watches are **off by default**. **You** turn them on by creating a regular file (not a symlink)
`~/.config/slimemold/watches.toml` beside `config.toml`:

```toml
enabled = true

[version_sources.widget]
command = ["/bin/echo", "widget 1.2.3"]
prefix = "widget "
```

Using `/bin/echo` lets you test `installed-version` with no extra program and no GitHub token.
`command[0]` must be an absolute path without `..`.

### Who may register a watch

Every `slimemold watch` command checks who is calling using Bellhop's live binding database and
process ancestry (`/bin/ps`).

- **Allowed:** a verified named session on Claude Code, Codex, Pi or Antigravity (with its terminal
  sandbox disabled) that is listed in `clock_recipients` (`recipients.toml` or `config.toml`).
- **Refused:** your own terminal shell, unbound callers, forks, side sessions
  (`SLIMEMOLD_SIDE_SESSION`), unknown agents, agents outside `clock_recipients`, spores and job
  sessions.

If **you** run `slimemold watch list` from your own terminal:

- without `watches.toml`: `slimemold watch list: watches are off: ~/.config/slimemold/watches.toml is not configured and enabled`
- with `watches.toml` enabled: `slimemold watch list: caller is not a verified bound session (expected exactly one bound session in caller ancestry)`
- inside a sandbox blocking `/bin/ps`: `slimemold watch list: process list is blocked by the terminal sandbox; watches require a bound named session`

### Register and inspect a watch

Make sure `gardener` is on your recipient list (`clock_recipients = ["gardener"]` **above** `[homes]`
in `~/.config/slimemold/config.toml`, or in `rules/recipients.toml`) and running (step 7 of
[Getting started](getting-started.md#7-start-the-agent)). **The agent (`gardener`)** registers and
lists the watch inside its own session:

```sh
slimemold watch add installed-version --source widget --version 1.2.3 --interval 60 --expires-in 3600
slimemold watch list
```

```text
Watch b394d04819854f0b89c1d48b0d7e5250 registered for gardener: installed-version widget==1.2.3 (every 60s, expires 2026-12-31 22:24:37).
WATCH_ID                          KIND               TARGET         STATE   VERDICT  DELIVERY  EXPIRES
b394d04819854f0b89c1d48b0d7e5250  installed-version  widget==1.2.3  active  -        -         2026-12-31 22:24:37
```

`slimemold watch` has no `--config`, `--state-dir` or `--owner` flag. `list` and `show` are
read-only and never create `watches.sqlite3`; `list`, `show` and `cancel` see only the calling
agent's own watches. Pass `--all` to `watch list` to include settled and cancelled watches.

### Let the clock check it, and read what arrives

When **you** run `slimemold tick` (preview) while an `installed-version` watch is active, it reports
`"event": "watch"` with `"status": "due"` (or `"expire-planned"`), and `"event": "watch-delivery"`
with `"status": "delivery-due"` once a verdict is waiting to be delivered:

```text
{"event": "tick", "apply": false, "due": 0, "errors": 0, "at": 1798748687}
{"event": "watch", "status": "due", "watch_id": "b394d04819854f0b89c1d48b0d7e5250", "owner": "gardener", "kind": "installed-version", "apply": false, "at": 1798748687}
```

When **you** run `slimemold tick --apply`, Slime Mold evaluates the check, stores one terminal
verdict (`passed`, `expired` or `failed`) and sends one keyed Bellhop notice
(`bellhop send <owner> <notice> --wake --key slimemold-watch-ID-ATTEMPT`):

```text
{"event": "tick", "apply": true, "due": 0, "errors": 0, "at": 1798748688}
{"event": "watch", "status": "passed", "watch_id": "b394d04819854f0b89c1d48b0d7e5250", "owner": "gardener", "kind": "installed-version", "detail": "Installed version widget matched 1.2.3", "apply": true, "at": 1798748688}
{"event": "watch-delivery", "status": "delivered", "watch_id": "b394d04819854f0b89c1d48b0d7e5250", "owner": "gardener", "verdict": "passed", "message": "bh_3c16fb7eef5f", "key": "slimemold-watch-b394d04819854f0b89c1d48b0d7e5250-1", "apply": true, "at": 1798748688}
```

And **the agent** receives:

```text
From the clock, about watch b394d04819854f0b89c1d48b0d7e5250:
Kind: installed-version
Target: widget==1.2.3
Outcome: passed
Detail: Installed version widget matched 1.2.3
Key: slimemold-watch-b394d04819854f0b89c1d48b0d7e5250-1
```

If the agent is stopped when the notice arrives, `--wake` starts it (respecting pauses, recipient
lists, restart windows and provider holds). Notices and diagnostics never include raw command
output, tokens or external text.

**The agent** can inspect the settled watch with `slimemold watch show b394d04819854f0b89c1d48b0d7e5250`:

```text
Watch: b394d04819854f0b89c1d48b0d7e5250   Owner: gardener   Kind: installed-version   Target: widget==1.2.3
State: settled   Checked: 2026-12-31 21:24:48 (1 checks)
Verdict: passed (Installed version widget matched 1.2.3)
Delivery: delivered (attempt=1, message=bh_3c16fb7eef5f)
```

(Output shortened; each field prints on its own line with `Interval`, `Created` and `Expires`.)
When there is a delivery error, the latest one appears on a `Delivery error` line.
In `watch show --json`, read `last_delivery_error` for the recorded error. A first-try
delivery has `"last_delivery_error": null` and can have `"delivery_errors": 1` because
`delivery_errors` counts reservations toward the retry limit.

### Cancel an active watch

To cancel a watch before it matches or expires, **the agent** passes its ID to `slimemold watch
cancel` (for example after adding a pending watch for `--version 9.9.9`):

```sh
slimemold watch add installed-version --source widget --version 9.9.9 --interval 60 --expires-in 3600
slimemold watch cancel WATCH_ID
```

```text
Watch b6a0d7e08f244348bcb0f7482a4defec cancelled.
```

## Undo

These steps remove only what this page added. They leave `gardener`, `plants.csv`, `config.toml`
and any pre-existing rules or jobs untouched.

1. Cancel any active watch from the agent that registered it (`slimemold watch cancel WATCH_ID`).
2. Delete only the job folders and script added by this page, and remove `work/inbox` only if it is
   empty (it stays if notes of yours are in it):

   ```sh
   rm -rf ~/first-fleet/definitions/jobs/plant-count ~/first-fleet/definitions/jobs/note-triage
   rmdir ~/first-fleet/work/inbox
   rm -f ~/first-fleet/check-inbox.py
   ```

3. Delete `~/.config/slimemold/watches.toml` only if you created it for step 4; otherwise remove
   only the `[version_sources.widget]` table from it.
4. Delete `~/first-fleet/definitions/jobs/AGENTS.md` (and `~/first-fleet/definitions/jobs`) only
   if no other jobs live there.
5. Remove `clock_recipients = ["gardener"]` from `~/.config/slimemold/config.toml` only if you
   added it for step 4.
6. Stored history stays in `~/.local/state/slimemold/clock/` (`dispatch.sqlite3`, `jobs/`,
   `history.sqlite3`, `watches.sqlite3` and `watches.lock`); leave it in place if you still run this
   fleet. To remove everything from Getting started, follow
   [step 10 of Getting started](getting-started.md#10-take-everything-away).

## In full

### Defining jobs (`job.toml` and `jobs/`)

Put job definitions under `jobs/` inside `agents_dir` (from `config.toml`). Without `jobs/`,
nothing changes. Jobs reuse existing spore levels, the launcher, sandboxed checkouts, readiness,
close, alerts and run history without adding a separate daemon or changing the clock script.

- `jobs/AGENTS.md` is required whenever `jobs/` exists and supplies the shared role layer for every
  job session. It must be a non-empty regular UTF-8 file (not a symlink, up to 256 KiB).
- Each subdirectory `<name>` is a lowercase fleet name up to 60 characters and cannot collide with
  a permanent agent named `job-<name>`. Job directories cannot be symlinks.
- `brief.md` is a non-empty regular UTF-8 file (not a symlink, up to 16,384 bytes).
- `job.toml` is a regular UTF-8 file (not a symlink, up to 64 KiB). Unknown keys are refused.
- A bad `job.toml`, `brief.md` or unavailable level stops only that job and alerts once per
  distinct error without blocking valid jobs or failing the clock tick.

| Key | Required | Rule |
| --- | --- | --- |
| `level` | yes | Lowercase level from `spores/levels.toml` with at least one Claude Code, Codex or Pi profile. Jobs skip Antigravity and OpenCode profiles. |
| `project` | yes | Lowercase fleet name; selects `[spore_sandbox.repositories.<project>]` when sandboxed |
| `priority` | no | `"normal"` (default) or `"high"` (dispatches through `slow` / `stop` pacing holds) |
| `limit` | yes | Positive integer time limit in minutes (`>= 1`) from startup readiness |
| `cron` | one of `cron` or `[trigger]` | Five-field local-time cron string (must match at least once) |
| `[trigger].every` | with `[trigger]` | Positive integer polling interval in minutes (`>= 1`) |
| `[trigger].command` | one of `command` or `after_job` | Non-empty argv list executed directly without a shell |
| `[trigger].at_once` | no | Positive integer (`command` triggers only): max concurrent per-item runs; without it, one run at a time receives all new items; cannot combine with `cron` or `after_job` |
| `[trigger].after_job` | one of `command` or `after_job` | Lowercase name of another job with `[trigger]` (cannot reference itself or combine with `at_once`; an upstream job currently failing validation does not cascade-fail the downstream definition) |
| `[trigger].min_items` | no | Positive integer (`after_job` only, default `1`): wait until at least this many unread settled upstream runs exist |
| `[trigger].max_wait_minutes` | no | Positive integer (`after_job` only): start a smaller non-empty batch once the oldest unread run is this many minutes old |
| `[trigger].max_items` | no | Positive integer (`after_job` only, `>= min_items`): cap each batch to this many oldest settled runs |

Job attempts record `requests.lead = "job-<name>"` and are hidden from lead-facing readers
(`worker-idle`, `work`, `poll`).

### Triggers, `at_once` and `after_job`

#### Command trigger runtime

- Runs `command` directly (no shell) with closed stdin, only `PATH`, `HOME` and `LANG` in its
  environment, a 30-second timeout and a 1 MiB stdout cap (last 8 KiB of stderr kept; up to
  200 printable characters from the end appear in the error message, prefixed with `…` when cut,
  or the beginning of the last line when that line alone exceeds the limit).
- Must print a UTF-8 JSON array of objects, each with a unique non-empty printable string `"id"`
  (`NaN` and `Infinity` are rejected).
- Due trigger jobs run after cron schedules within a shared 60-second per-tick budget, ordered
  oldest-checked first (`last_checked_at`, then job name). Triggers deferred by the budget keep
  their `last_checked_at` and run first on the next tick.
- While starts are paused, or while a job has an active run (or all `at_once` slots full) or live
  pinned processes from a prior attempt (without `at_once`), or process liveness cannot be verified,
  trigger commands are not run and no `skipped` row or history event is recorded (`last_checked_at`
  stays unchanged). For `at_once`, per-item prior-process checks skip only that item, not the
  trigger command.
- New items are written to `<state_dir>/jobs/<name>/inputs/<run_id>.json` and passed in the
  job session's start prompt as `Trigger input file: ...`.
- Items are marked handed over in `job_trigger_items` only when the job session files a result via
  `slimemold job finish` (including with `--failed`), which also clears prior failure counts. If
  two runs carrying an item end `failed` or `forced` without filing a result, the item is recorded
  in `job_trigger_items` and given up (`gave up trigger items after 2 runs without a result: ...`),
  noted in both the run reason and alert.

#### One run per item (`at_once`)

```toml
level = "low"
project = "widgets"
limit = 240

[trigger]
command = ["/usr/local/bin/next-tasks"]
every = 5
at_once = 4
```

- Each new item gets its own run (with only that item in its input file), up to `at_once` active
  runs at the same time. Combining `cron` with `at_once` is refused.
- While fewer than `at_once` runs are active, the trigger command is polled again even though runs
  are active; once all slots are taken it is not polled, and `last_checked_at` stays unchanged so it
  runs as soon as a slot frees.
- An item may include an optional `"project"` (a lowercase fleet name) that overrides `job.project`
  for that run alone, selecting `[spore_sandbox.repositories.<that project>]` and applying that
  project's dispatch rules. An invalid `"project"` is rejected once with a
  `slimemold-job-item-<job>-<digest>` alert, a `job-item-error` history event and a `skipped` run,
  is recorded in `job_trigger_items` as given up, and stops no other item. A valid project with no
  configured sandbox repository fails through the run's normal start failure.
- Active items are never offered to a second run (including after a watcher crash or clock restart);
  items beyond `at_once` stay new and start as slots free.
- Time limit, warning, forced end, retry, checkout cleanup, prior-process checks and the
  two-failure give-up rule all apply per item.
- Pacing holds start nothing and hand nothing over; the next poll retries them.
- By hand, `slimemold job run <name>` polls the trigger itself, starts one run for the next new
  item, exits `2` (`skipped`, `no new trigger items`) when none exist, and exits `2` (`busy`) when
  all `at_once` slots or all offered items are busy.

#### Downstream batching (`after_job`)

```toml
level = "mid"
project = "widgets"
limit = 30

[trigger]
after_job = "build-queue"
every = 5
min_items = 4
max_wait_minutes = 60
max_items = 8
```

- Reads `job_trigger_items` joined with `job_runs` for `after_job` directly from
  `dispatch.sqlite3` without spawning a command. The upstream job must define `[trigger]`; manual
  runs without trigger items are not passed on.
- Eligible upstream runs are ended runs in `succeeded`, `failed` or `forced` whose items settled in
  `job_trigger_items` — both runs that filed a result and runs that exhausted their retries without
  one (`skipped` and `missed` are ignored; runs already handed over to this downstream job are
  excluded), ordered oldest first by `(ended_at, run_id)`.
- A batch starts once at least one unread run exists and either `len(unread) >= min_items` or
  `max_wait_minutes` has passed since the oldest unread run's `ended_at`. Without
  `max_wait_minutes`, a remainder smaller than `min_items` waits indefinitely.
- On first start, `after_job` sees the upstream job's entire un-handed-over history, so set
  `max_items` to bound batch size.
- Each entry in the input file has the shape:
  `{"id": "<upstream_run_id>", "item": "<item_key>", "project": "<project_or_null>", "result": "<result_path_or_null>"}`
  (`item` is `""` for an upstream run that shared several items). Hand-over and the two-failure
  give-up rule are keyed by the upstream `run_id`.

### Results, auto-close, limits and recovery

- **Filing a result:** the job session writes a non-empty regular UTF-8 file (not a symlink, up to
  512 KiB, outside the git checkout if sandboxed) and runs
  `slimemold job finish --result FILE [--failed] [--state-dir PATH] [--json]`.
- If sandboxed, grant the job session read access to `<state_dir>/jobs/` so it can read
  `Trigger input file` and `Last result file`.
- `job finish` records the result and close request in `dispatch.sqlite3`. The watcher writes
  `<state_dir>/jobs/<name>/results/<run_id>.md`, waits for exit (nudging a Claude job session after 30
  seconds; wait ends at `min(finishing_start + 120, warned_at + 60)` when already warned, or
  `min(finishing_start + 120, max(limit_deadline, finishing_start) + 60)` otherwise), cleans up the
  checkout (`accepted = true` only on success), and passes that path to the next run as
  `Last result file`.
- **Result always stands:** a filed result stays `succeeded` or `failed` even if close must
  force-end the job session (`"forced_close": true`, `"end_kind": "forced_close"`, no alert on
  `succeeded`) or leaves trouble behind (`still_running`, `not_observed`, `refused`, which skip
  checkout cleanup and alert even on `succeeded`).
- **Time limit & forced end:** once `started_at + limit * 60` passes, the watcher sends one
  warning giving the job session 60 seconds to finish. After grace, it verifies process ownership and
  Bellhop bindings, closes the private tmux pane and terminates the detached Codex app-server and
  surviving verified `(pid, started_at)` processes (`SIGTERM`, then `SIGKILL` after grace). Any
  uncertainty fails closed and terminates nothing.
- **Watcher recovery:** when `slimemold tick --apply` creates a run, it spawns a detached watcher
  (`slimemold job run <name> --resume <run_id> ...`). Both watcher claiming and recovery retry one
  timed-out process-list read within a 6-second budget (3 seconds per read) and record errors
  instead of reporting `already_watched`. If a watcher dies mid-run or never registers within 15
  seconds, the next applied tick records the reason in `history.sqlite3` and restarts it from
  `dispatch.sqlite3` alone—even while paused or after `job.toml` changes or is removed. Recovery
  tracks each unclaimed restart attempt in `dispatch.sqlite3` (`job_watcher_restarts`, recording
  when the restart was requested and when the spawner returned) and ends a `starting` run with no
  watcher and no attempts after two completed restarts (three starts in all) once 15 seconds have
  passed since the last spawn, alerting once.
- **Never twice:** without `at_once`, at most one active run (`starting`, `running`, `finishing`)
  exists per job, and starts also check pinned processes of prior attempts (recent 10 plus any with
  `end_kind` in `still_running`, `not_observed`, `refused`), failing closed if the process table
  cannot be read. With `at_once`, both rules apply per item. A blocked schedule slot or manual
  `job run` records `skipped` (exit `2` for manual) without alerting.
- **Late rather than lost:** missed cron slots stay pending during downtime, pause or pacing holds
  and run once conditions clear. If a newer slot arrives first, the gap collapses into one alerted
  `missed` row and the latest slot runs.
- **Holds during startup:** if a pause or subscription pacing blocks an automatic run after the
  clock creates it, the watcher records `skipped`. The clock tries the slot again when the hold
  clears. Trigger items stay eligible at the next poll and keep their previous failure counts.
- **Start retry:** a failure before readiness verifies try 1 exited (force-ending pinned processes
  if needed), cleans up try 1's checkout and retries once as try 2 within the 300-second startup
  deadline.
- **Alerts and history:** faults (`failed`, `forced`, `missed`, or `end_kind` in `still_running`,
  `not_observed`, `refused`) and definition, availability, schedule, trigger or item errors emit
  alerts immediately when `alerts.toml` is configured, with pending/retry delivery on
  `slimemold nudge --as-clock --apply` (nothing on clean `succeeded`, `forced_close` `succeeded` or
  `skipped`). Keys are `slimemold-job-<run_id>`, `slimemold-job-{def,avail,sched,trigger,item}-<job>-<digest>`,
  and `slimemold-job-avail--p<tag>-<digest>` for per-project availability errors. Lifecycle events
  (`job-started`, `job-finished` including `skipped`/`missed`, `job-start-retry`, `job-limit-warned`,
  `job-definition-error`, `job-trigger-error`, `job-item-error`, and `job-schedule`/`job-trigger`
  on availability errors) are appended to `history.sqlite3`. `slimemold spore list --json` tags job
  attempts with `"kind": "job"`, `"job"` and `"job_run"`.
- **Inspecting JSON and text:** `job list` and `job show` are read-only and never create
  `dispatch.sqlite3`. In text mode, they show the `ACTIVE` column, `Active:` line, `ITEM` column and
  `Project:` line (in `job show <run_id>`). For valid jobs, JSON output includes `active_runs`
  (each entry with an `item`) beside `active_run`, and omits `"result"` (keeping `"result_path"`).
  In `job list --json`, a valid job with a failed trigger check has `"status": "trigger-error"`
  and a `"trigger_error"` field with the reason.
  Error entries in `job list --json` contain only `name`, `status`, `error`, `path` and `last_run`.
  Pass a 32-hex run ID to `job show <run_id> --json` to read `"result"`.

### `watches.toml` keys and bounds

Place `watches.toml` (regular file, not a symlink, up to 64 KiB) beside `config.toml`. Unknown keys
are refused.

| Key | Default | Bounds | Purpose |
| --- | --- | --- | --- |
| `enabled` | `true` | boolean | Master switch (missing file or `false` keeps watches off) |
| `min_interval_seconds` | `60` | `10..604800` | Shortest allowed `--interval` |
| `max_interval_seconds` | `max(86400, min)` | `min..604800` | Longest allowed `--interval` |
| `default_interval_seconds` | `300` (clamped to `min..max`) | `min..max` | Interval when `--interval` is omitted |
| `max_ttl_seconds` | `604800` | `60..2592000` | Maximum watch lifetime (seconds) |
| `check_timeout_seconds` | `15` | `1..60` | Timeout per check execution |
| `tick_budget_seconds` | `30` | `1..120` | Shared per-tick budget for watches |
| `max_checks_per_tick` | `10` | `1..100` | Max checks evaluated per tick |
| `max_deliveries_per_tick` | `10` | `1..100` | Max deliveries attempted per tick |
| `max_active_watches` | `64` | `1..512` | Active watch cap across all owners |
| `max_active_per_owner` | `min(16, max_active)` | `1..max_active` | Active watch cap per owner |
| `max_history_entries` | `256` | `1..4096` | Retained settled/cancelled watch rows |
| `max_consecutive_errors` | `5` | `1..50` | Check errors before verdict `failed` |
| `max_delivery_attempts` | `5` | `1..20` | Delivery attempts / status polls before retiring |
| `retry_delay_seconds` | `300` | `10..86400` | Base delay between delivery retries |
| `allowed_repos` | `[]` | distinct `owner/name` (lowercased) | GitHub repositories allowed for `pr-merged` and `release-published` |
| `[version_sources.<name>]` | `{}` | `command` (required, `command[0]` absolute without `..`), `prefix` (optional non-empty single-line printable string) | Trusted executables for `installed-version` watches |

GitHub watches run during `slimemold poll --apply` in a bounded tail (capped at
`min(tick_budget_seconds, 15)` seconds) using read-only `GH_TOKEN_<OWNER>` or `GH_TOKEN` in the
poll environment. They query `https://api.github.com/graphql` directly (never `gh`, ambient CLI
logins, caller tokens or child credentials). Missing, empty or syntactically invalid tokens defer
the watch with a fixed token-free diagnostic without charging checks, errors or batch slots, so
other repositories with authority still run. Without configured `poll --apply` and valid read
authority before expiry, GitHub watches stay pending until `slimemold tick --apply` expires them.
Watches never run custom caller commands or modify external task trackers; for
`[version_sources]`, callers pick only the source name and exact expected version string.

### Watch checks, caller boundary and delivery

- **Caller verification:** derives the agent from Bellhop's live binding database (schema 3 or 4),
  kernel process ancestry (`/bin/ps`), process start time, direct harness-or-shell lineage,
  `agents_dir` and the recipient list (`recipients.toml` or `clock_recipients`). Accepts Claude
  Code, Codex (`app_server_pid`), Pi and Antigravity (sandbox disabled). Rejects unbound callers,
  forks, side sessions (`SLIMEMOLD_SIDE_SESSION`), stale/ambiguous bindings, unknown agents, agents
  outside `clock_recipients`, spores and job sessions recorded in `dispatch.sqlite3`, writing no
  state. This is a same-user trust boundary, not OS-user isolation.
- **`pr-merged`:** run by `slimemold poll --apply`. `OPEN` and unmerged `CLOSED` stay `pending`; a
  missing/null pull request is a check error (`not_found`). `MERGED` passes only with a matching
  URL, non-zero 40-hex `mergeCommit.oid` and timezone-aware `mergedAt`.
- **`release-published`:** run by `slimemold poll --apply`. Explicit `null` (without GraphQL
  errors) or draft releases stay `pending`. Only a published non-draft release with matching tag,
  matching repository URL and timezone-aware `publishedAt` passes.
- **`installed-version`:** run by `slimemold tick --apply` with closed stdin, minimal environment
  (`PATH`, `HOME`, `LANG`), timeout and 64 KiB stdout cap (8 KiB stderr cap). Expects one non-empty
  line (after stripping optional `prefix`) matching a version string. Exact match passes; another
  valid version stays `pending`.
- **Errors and expiry:** unavailable tools, network/HTTP errors, timeouts, malformed responses and
  target mismatches are check errors, never success. Reaching `max_consecutive_errors` produces
  `failed` with a fixed error code. Wall expiry is rechecked before and after each check so crossing
  `expires_at` produces `expired` (expiry truncation is not a budget deferral or check error).
  Notices and diagnostics never include raw stdout/stderr, tokens, credentials or untrusted external
  text.
- **Delivery (`tick --apply` only):** `poll --apply` only stores results and never sends. One
  terminal verdict (`passed`, `expired`, `failed`) is stored in `watches.sqlite3` before delivery,
  and `settled`, `notifying` and `cancelled` watches are never evaluated again. Temporarily held
  notices (`provider-held`, `provider-unreadable`, `restart-window`) are skipped without charging
  slots or retries so other eligible recipients are still served. Removing an agent from
  `clock_recipients` retires its active watches to `cancelled` and pending notices to `settled`
  (`delivery_state = "failed"`) without sending when next visited on a due check, delivery or
  expiry, releasing live capacity.
- **Delivery receipt states.** Use `bellhop status <message-id>` with the ID from the delivered
  message or from `watch show`. The key in the notice identifies the delivery attempt in Bellhop.
  - **`delivered`:** `confirmed` or `read` receipt, or normal `sent` without `outcome unknown`.
  - **`unconfirmed`:** Bellhop already holds a message ID that stays `pending`/`sending`, or `sent`
    with detail `outcome unknown` (or `outcome unknown; ...`), past `max_delivery_attempts` status
    polls; or status lookup retries exhaust (transport errors, empty/unknown-ID replies, or an
    interrupted pre-reserved budget). Slime Mold never resends or allocates a new key.
  - **`failed`:** confirmed Bellhop `failed` receipt (retried up to `max_delivery_attempts` with
    incremented keys), send transport errors exhausting retries before a verified message ID, or a
    recipient removed from `clock_recipients`. Lost replies reuse the same key, recipient and body.
    In `watch-delivery` events, a settled `failed` delivery prints `"status": "gave-up"`.
- **Timing flags:** `--expires-at` accepts Unix epoch seconds or a timezone-aware ISO-8601
  timestamp.
- **State files:** private `<state_dir>/watches.sqlite3` and `<state_dir>/watches.lock` (mode
  `0600`).

### Commands and exit codes

| Command | Typical exits | Who runs it |
| --- | --- | --- |
| `slimemold job list [--config PATH] [--state-dir PATH] [--json]` | `0`, `1` error | you or an agent |
| `slimemold job show <name\|run_id> [--limit N] [--config PATH] [--state-dir PATH] [--json]` | `0`, `1` error | you or an agent |
| `slimemold job run <name> [--config PATH] [--state-dir PATH] [--json] [--resume RUN_ID] [--as-clock]` | `0` `succeeded` (or `already_watched` on `--resume`), `1` `failed`/`forced`/error, `2` `busy`/`skipped`/`paused`/`unavailable`, `3` pacing deferred, `130` interrupted | you (clock service also spawns `--resume`, and uses `--as-clock`) |
| `slimemold job finish --result FILE [--failed] [--state-dir PATH] [--json]` | `0` filed, `1` refused/error | the job session only |
| `slimemold watch add pr-merged --repo OWNER/NAME --pr NUMBER [--interval S] (--expires-in S \| --expires-at TS) [--json]` | `0`, `1` refused/error | named agent session |
| `slimemold watch add release-published --repo OWNER/NAME --tag TAG [--interval S] (--expires-in S \| --expires-at TS) [--json]` | `0`, `1` refused/error | named agent session |
| `slimemold watch add installed-version --source NAME --version VER [--interval S] (--expires-in S \| --expires-at TS) [--json]` | `0`, `1` refused/error | named agent session |
| `slimemold watch list [--all] [--json]` | `0`, `1` refused/error | named agent session |
| `slimemold watch show WATCH_ID [--json]` | `0`, `1` refused/error | named agent session |
| `slimemold watch cancel WATCH_ID [--json]` | `0`, `1` refused/error | named agent session |

## Where to go next

- [Schedules and the clock](schedules-and-the-clock.md), [Spores and levels](spores-and-levels.md)
  and [Alerts and the daily digest](alerts-and-the-daily-digest.md): agent schedules, recipient
  lists, levels, profiles and alert delivery.
- [All guides](README.md): the rest of the user guides (including Updating and rolling back, which
  covers rolling back past jobs and watches).
- [Commands](commands.md#job), [Commands](commands.md#watch) and
  [Configuration files](configuration-files.md#jobtoml): complete lookup entries.
