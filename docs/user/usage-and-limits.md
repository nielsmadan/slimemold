# Usage and limits

> [!WARNING]
> Slime Mold is pre-alpha. It runs on one Mac today, and commands, files and formats change without
> notice. Follow this page to try it out, not to depend on it.

At the end of this page you can read each agent's daily token usage, check how much room each
subscription has left, hold back work when a subscription runs ahead of its pace, and keep agents
working on another provider when one runs out. The configuration files stay in `~/first-fleet` and
`~/.config/slimemold/` until you remove them in [Undo the examples](#undo-the-examples).

The first half answers four questions with only what you need the first time. Everything else is in
[In full](#in-full) below.

1. [What has each agent used?](#1-what-has-each-agent-used)
2. [How much of my subscription is left, and may I start more?](#2-how-much-of-my-subscription-is-left-and-may-i-start-more)
3. [What happens when a subscription is used up?](#3-what-happens-when-a-subscription-is-used-up)
4. [What do I do when the numbers are missing or old?](#4-what-do-i-do-when-the-numbers-are-missing-or-old)

**You need:**

- for questions 1 and 2: the setup from steps 1 to 6 of [Getting started](getting-started.md), with
  `~/first-fleet` in place and `slimemold` on your `PATH`, plus
  [Ringleader](https://github.com/nielsmadan/ringleader) (`rl`) for daily token usage and the
  default pacing command;
- on top of that, for question 3 and `[notices]`: a recipient list (see
  [Configuration files](configuration-files.md#recipientstoml)); and to actually start an agent on a
  second provider, that agent program configured under `[homes]` in `config.toml` and in
  `launcher.toml`;
- for the automatic parts (scheduled refreshes, pacing notices, nightly moves and automatic
  outages): the clock as a service (see
  [Schedules and the clock](schedules-and-the-clock.md#4-run-the-clock-as-a-service)).

If `~/.config/slimemold` belongs to a fleet you depend on rather than the Getting started example,
do not copy these example files there: `slimemold sync` updates Bellhop entries immediately, and
`provider out --yes` asks running agents to exit and restarts them.

> [!NOTE]
> The commands shown with output on this page were tried on macOS with Slime Mold
> `0.6.2+c0f6eb8c0251` in an empty throwaway home using stand-in scripts for `rl` and made-up
> numbers only (never real agent stores or logins). The stand-in `usage` script returned a synthetic
> `version: 1`, `kind: "usage_daily_totals"` document; real installations use Ringleader instead.
> These parts were **not** run:
>
> - real `rl usage daily --totals` and `rl usage limits --json` against real agent homes or
>   subscriptions;
> - `slimemold tick --as-clock --apply` (automatic usage refreshes, `pace.json` refreshes,
>   unknown-figure alerts, `[notices]` delivery, `skip_at_stop` launch holds, nightly moves,
>   automatic outages at `out_at`, and automatic returns);
> - `slimemold provider out` and `slimemold provider back` (preview, `--yes`, `--force` and
>   `--no-session`), because both always use the OS account's real home and have no `--config` or
>   `--state-dir` flag;
> - `slimemold dispatch` with `pace.toml` or an active outage, and `usage refresh` attribution
>   against real `launches/`, `attached-sessions/`, `child-runs/` or `dispatch.sqlite3` records;
> - multi-provider failover and Pi sessions tracked in `provider-out.engines.json`.

## 1. What has each agent used?

Slime Mold saves a daily token-usage report for the last 30 **closed** calendar days (today is never
collected). It stays off until `~/.config/slimemold/usage.toml` exists.

Create `~/.config/slimemold/usage.toml`:

```toml
at = "00:30"
zone = "UTC"
```

With `claude = "~/first-fleet/claude"` under `[homes]` in `config.toml`, this reads
`~/first-fleet/claude/projects`. Each configured home supplies a [default root](#daily-usage-in-full).

Refresh one closed day (this example uses `2026-12-30` as yesterday; omit `--day` to refresh
yesterday in `zone`):

```sh
slimemold usage refresh --day 2026-12-30
```

```text
slimemold usage refresh: ok (2026-12-30)
```

Read the saved report (read-only; it never calls `rl` or writes state):

```sh
slimemold usage report --json
```

```json
{"schema_version": 1, "status": "ok", "generated_at": 1798741509, "zone": "UTC", "days": ["2026-12-30"], "warnings": [], "rows": [{"day": "2026-12-30", "agent": null, "group": null, "project": null, "harness": "claude", "model": "claude-haiku-example", "input": 12000, "output": 3400, "cache_read": 45000, "cache_write": 2000, "cost": 0.042, "cost_partial": false}], "coverage": [{"day": "2026-12-30", "harness": "claude", "complete": true, "reason": null, "excluded_sessions": 0}]}
```

How to read one row:

- `agent`, `project`, `group`: who used the tokens (`group` is `"spore"` for spores;
  unmatched sessions like this example show `null`).
- `harness`, `model`: which agent program and model ran.
- `input`, `output`, `cache_read`, `cache_write`: non-overlapping token counts from Ringleader.
- `cost`, `cost_partial`: Ringleader's list-price estimate in USD (`null` when unpriced), and
  whether some tokens were unpriced or the cost is a floor.
- `coverage`: whether that day's read was `complete` for each configured agent program.

Missing, stale, paused, unconfigured or unreadable reports always print an explicit `status` and
warning code, never zeros. For optional keys (`recheck_at`, `paused`, `[agent_groups]`), attribution
rules, source gaps and clock retries, see [Daily usage in full](#daily-usage-in-full).

## 2. How much of my subscription is left, and may I start more?

`slimemold pace` shows how much of each subscription's weekly or monthly window is used, how far
under or over today's share it is (**room**), and its **level**: `ok`, `slow` or `stop`. `pace`
only reads saved figures; it shows `unknown` until the clock service has fetched numbers once.

- **Today's share** is `day_number × 100 / days_in_window` (each day starts at `day_start`,
  default `05:00` in `zone`, default `UTC`).
- **Room** is `share − used` in percentage points. Positive room is under today's share; negative
  room is ahead of it.
- **Levels** compare `room` with `slow` (default `0`) and `stop` (default `-14`): `ok` when
  `room > slow`, `slow` when `stop < room <= slow`, and `stop` when `room <= stop`.
- **Reserve:** optional `reserve` (percent) keeps that much of each weekly or monthly window for
  other uses: once only that much is left, `slimemold dispatch --level` starts no new spore on the
  subscription, not even with `--priority high`, until the reset. `slow` and `stop` above `0` (for
  example `slow = 10`, `stop = 5`) hold back a margin inside today's share that `--priority high`
  can still spend; `reserve` holds until the reset.
- **Surplus:** optional `surplus` and `surplus_end` mark subscriptions with plenty of room left.
- **Use up:** optional `[use_up]` spends what is left of a window in the last hours before its
  reset instead of holding it back; in those hours that window's reserve gives way to `leave`.

### Worked example

Suppose `zone = "UTC"`, `day_start = "05:00"`, and today is **Thursday 2026-12-31** after `05:00`.
All three subscriptions reset on **Monday 2027-01-04 05:00 UTC**, so the 7-day week started on
Monday 2026-12-28 05:00 UTC. Today is **day 4 of 7**, so today's share is `4 × 100 / 7 = 57.1%`
(exact `57.142857…`). With `slow = 0`, `stop = -14`, `short_limit = 90`, and (for `anthropic`)
`surplus = 20`, `surplus_end = 15`:

| Subscription | Used | Calculation (`57.14 − used`) | Room | Level | Extra flag |
| --- | --- | --- | --- | --- | --- |
| `anthropic` | `28%` | `57.14 − 28` | `+29.1` | `ok` (`29.1 > 0`) | `surplus` (`29.1 >= 20`) |
| `openai` | `63%` | `57.14 − 63` | `-5.9` | `slow` (`-14 < -5.9 <= 0`) | none |
| `google` | `75%` | `57.14 − 75` | `-17.9` | `stop` (`-17.9 <= -14`) | short window at `92% >= 90%`, full until reset |

If `anthropic`'s room later drops to `+17.0`, `surplus` stays on (still `>= surplus_end = 15`).
Below `+15.0` it turns off, and turns back on only at `+20.0`.

### Set up `pace.toml` and check `slimemold pace`

Create `~/.config/slimemold/pace.toml` with the smallest configuration (one subscription, no
optional keys). Name the section to match `strengths.toml` and `spores/levels.toml`; `provider` and
`account` match Ringleader's `rl usage limits --json`:

```toml
[subscriptions.anthropic]
provider = "claude"
account = "account-1"
weekly = "weekly"
```

Run `slimemold pace`:

```sh
slimemold pace
```

Before the clock service has fetched numbers once, it prints:

```text
anthropic  unknown
```

Once fetched (for the three-subscription worked example above, see
[Subscription pacing in full](#subscription-pacing-in-full)), each line shows level, optional
`surplus` or `use up`, percentage used, room, reset time and age. Add `--json` for the same fields as JSON
(note that when `known` is `false`, `--json` still prints `"level": "ok"` until a reading arrives).

### What each level holds back

| Level | Dispatched spores (`slimemold dispatch --level`) | Running agents (with `[notices]`) | Scheduled launches (with `skip_at_stop`) |
| --- | --- | --- | --- |
| `ok` | Eligible; one being used up before its reset goes first, then most room wins (within 5 points: last choice, else earliest reset) | Told to resume on change from `slow` or `stop` | Launched as scheduled |
| `slow` | Skipped for ordinary work; eligible only with `--priority high` **and** no `ok` (or unpinned `unknown`) available subscription | Told to slow down | Launched as scheduled |
| `stop` | Skipped for ordinary work; eligible only with `--priority high` **and** no `ok` (or unpinned `unknown`) available subscription | Told to take high priority work only | Recorded as `deferred` with reason `<provider> subscription is at stop` (then `skipped` if the window expires) |
| `unknown` (unpinned) | Treated as usable | Left alone | Launched as scheduled |
| `[use_up]` rest reached | Skipped until the reset, even with `--priority high` | Follow the weekly/monthly level | Follow the weekly/monthly level |
| at its `reserve` | Skipped until the reset, even with `--priority high` | Follow the weekly/monthly level | Follow the weekly/monthly level |
| full short window | Skipped until `full_until`, even with `--priority high` | Follow the weekly/monthly level | Follow the weekly/monthly level |

### Pin, notify and move

Hold a subscription at a level until a local time in `zone`, or release the pin early:

```sh
slimemold pace pin anthropic stop --until "2027-01-01 12:00"
slimemold pace unpin anthropic
```

```text
anthropic  pinned stop until 2027-01-01 12:00  unknown
anthropic  unknown
```

Add `[notices]` to `pace.toml` to message idle running agents on the recipient list when their
subscription changes level (an empty table turns on the default texts):

```toml
[notices]
exempt = ["gardener"]
skip_at_stop = ["monitor-example"]
```

Add `[move]` to `pace.toml` (for moving agents, you also add `strengths.toml` in step 3) to shift
permanent agents overnight before a subscription runs low **and** to trigger automatic outages when
a window reaches `out_at` (default `99%`; previously `100%`):

```toml
[move]
at = "03:50"
latest = "05:00"
leave = 0
back = 5
out_at = 99
```

Preview it with `slimemold pace move` (run `slimemold sync` first if you have never synced yet).
Details on windows, staleness, dispatch refusals, `[notices]` and `[move]` are in
[Subscription pacing in full](#subscription-pacing-in-full) and
[Notices and nightly moves in full](#notices-and-nightly-moves-in-full).

## 3. What happens when a subscription is used up?

Create `~/first-fleet/definitions/strengths.toml` to map equivalent models across providers. Every
row must name the same set of providers:

```toml
[light]
anthropic = { harness = "claude", model = "haiku", effort = "low" }
openai = { harness = "codex", model = "mini-example", effort = "low" }
```

Because `gardener` matches `[light]`, add `codex = "~/first-fleet/codex"` under `[homes]` in
`~/.config/slimemold/config.toml` (without it, `sync` exits `1` with `missing homes.codex`),
create the folder, and run `slimemold sync`:

```sh
mkdir -p ~/first-fleet/codex
slimemold sync
```

```text
Synced 1 agents: gardener
```

Passing `sync` checks `config.toml` only; before an agent can start on Codex, add `[codex]` to
`launcher.toml`, install hooks and log in (see
[With another agent program](getting-started.md#with-another-agent-program)).

When a provider is out:

- **Agents with a matching row** move to an open provider in their row (shared evenly across open
  providers). Running sessions on the out provider are asked to save and exit and restarted in the
  new place.
- **Agents with no matching row** (or when every provider in their row is out) **wait**: nothing can
  start them until their provider is back, while a running session is left alone until its turn
  ends.
- **Dispatched spores** skip the out provider; already-running spores keep going.
- With `[move]` enabled, a weekly or monthly window reaching `out_at` (default `99%`; previously
  `100%`) triggers an automatic outage until its reset (without `--force`) so running agents still
  have allowance to save and exit.

Check whether any provider is out:

```sh
slimemold provider status
```

```text
No provider is out.
```

Take a provider out by hand (preview first without `--yes`), or end an outage early:

```sh
slimemold provider out openai --until "2027-01-28 10:20"        # preview only
slimemold provider out openai --until "2027-01-28 10:20" --yes  # apply
slimemold provider back openai --yes                            # end early
```

When the outage time passes, spore profiles open immediately and the next clock tick restores
Bellhop entries and starts waiting agents that have queued messages (agents on another provider
switch back at their next start). `provider back --yes` does the same early. For matching rules,
Pi tracking, `--force` and interrupted runs, see
[Provider failover in full](#provider-failover-in-full).

## 4. What do I do when the numbers are missing or old?

- **`usage report` says `stale`:** check whether the clock ran after `at`, or run
  `slimemold usage refresh`.
- **`usage report` says `missing`:** no report exists yet, all days aged past 30 days, or `zone`
  changed. Run `slimemold usage refresh`.
- **`usage report` says `paused`:** `paused = true` in `usage.toml`, or (with `--as-clock`) the
  clock pause marker is active or unreadable or policy is unavailable. Saved data is untouched.
- **`usage report` says `unconfigured`:** `usage.toml` is missing. Create it (step 1).
- **`usage report` says `unreadable`:** fix `usage.toml`; a bad `usage-report.json` is moved aside
  on the next refresh that saves a report.
- **`usage report` has `coverage_partial`:** inspect `coverage[].reason` (`missing_usage` keeps
  totals; `source_changed` / `source_unavailable` mark a source gap).
- **`pace` shows `unknown` or `unknown (last LEVEL)`:** run `rl usage limits --json` by hand, check
  `max_age_minutes` in `pace.toml` (default `60`) and the clock service, or use `slimemold pace pin`
  to hold a level.
- **`~/.config/slimemold/provider-out.json` is unreadable:** fix it, or remove it and run
  `slimemold sync` right away.
- **`~/.config/slimemold/provider-out.sides.json` is missing or damaged:** run `slimemold sync` to
  rebuild it.
- **`~/.config/slimemold/pace.toml` is unreadable:** `sync` keeps nightly places with a warning;
  fix `pace.toml`.
- **`~/.config/slimemold/pace-move.json` is unreadable:** `sync` and `provider back --yes` exit
  `1`; fix or remove it and run `slimemold sync`.

See [Troubleshooting and rollback in full](#troubleshooting-and-rollback-in-full) for error codes,
window-reset behavior and rollback links.

## Undo the examples

If any provider is marked out, run `slimemold provider back PROVIDER --yes` first. If you added
`codex` under `[homes]` in `~/.config/slimemold/config.toml` only for this trial, remove that line
(and `~/first-fleet/codex`) before running `slimemold sync`:

```sh
rm -f ~/.config/slimemold/usage.toml ~/.config/slimemold/pace.toml ~/first-fleet/definitions/strengths.toml
rm -f ~/.local/state/slimemold/clock/usage-report.json ~/.local/state/slimemold/clock/usage-refresh.json ~/.local/state/slimemold/clock/usage.lock
rm -f ~/.local/state/slimemold/clock/pace.json ~/.local/state/slimemold/clock/pace.lock ~/.local/state/slimemold/clock/pace-notices.json
slimemold sync
```

## In full

When testing a separate location, `usage`, `pace` and `provider status` accept `--config` (and
`usage` and `pace` also accept `--state-dir`). Interactive `usage` commands honor
`$XDG_CONFIG_HOME/slimemold/usage.toml` and `$XDG_STATE_HOME/slimemold/clock` (defaulting to
`~/.config/slimemold/usage.toml` and `~/.local/state/slimemold/clock`); pass `--as-clock` to read
the clock service's own paths and pause policy. `provider out` and `provider back` always use the
OS account's real home and clock paths, with no `--config` or `--state-dir` flag.

### Tools needed by each part

| Part | Extra tool needed | What happens without it |
| --- | --- | --- |
| Daily token usage (`usage`) | Ringleader (`rl` with `usage daily --totals`) | `usage refresh` reports `ringleader (rl) is not installed` and leaves any saved report untouched; `usage report` still reads an existing file |
| Subscription pacing (`pace`) | Ringleader (`rl usage limits --json`), or a custom `command` printing the same JSON format; clock service to refresh `pace.json` | Readings stay `unknown`; `pace` itself never runs `command` |
| Pacing notices (`[notices]`) | Bellhop, Hooklinesinker, clock service and a recipient list | No notices are sent; `skip_at_stop` still needs the clock service to hold scheduled launches |
| Nightly moves (`[move]`) and automatic outages | `strengths.toml`, clock service and a recipient list | Agents stay on their own provider unless you run `provider out` |
| Manual failover (`provider out` / `back`) | `strengths.toml` and a recipient list (Bellhop and tmux for restarting sessions) | Without `strengths.toml`, every agent of the provider waits; sessions not on the recipient list change only at their next start |

### Daily usage in full

Before `usage.toml` exists, `slimemold usage report --json` returns:

```json
{"schema_version": 1, "status": "unconfigured", "generated_at": null, "zone": null, "days": [], "warnings": ["snapshot_unconfigured"], "rows": [], "coverage": []}
```

After creating `usage.toml` and before the first refresh, it returns:

```json
{"schema_version": 1, "status": "missing", "generated_at": null, "zone": "UTC", "days": [], "warnings": ["snapshot_missing"], "rows": [], "coverage": []}
```

Optional keys in `usage.toml`:

- `recheck_at`: a later `HH:MM` in `zone` (strictly after `at`) to refresh yesterday once more so
  late-arriving data replaces an earlier snapshot.
- `paused = true`: stops refreshes and makes `usage report` return `status: "paused"` without
  deleting the saved file.
- `timeout_seconds` (1–1800, default `300`) and `max_output_bytes` (1 MiB–512 MiB, default 256 MiB).
- `ringleader`: command name, `~/…`, or absolute path (default `"rl"`).
- `[agent_groups]`: maps exact permanent agent names (`agent` set, `project` `null`) to printable
  display labels (no leading or trailing space, at most 64 characters, not `"spore"` in any case,
  and not a spore handle `spore-<32 hex>`) shown in `usage report`'s `group` field in place of
  the agent's folder. Keys cannot be spore handles either.

Slime Mold reads `[homes]` from the `config.toml` beside the usage file, including when you pass
`--config`. Each configured home supplies one default root.

| Harness | Default root |
| --- | --- |
| `antigravity` | `<home>/.gemini/antigravity-cli` |
| `claude` | `<home>/projects` |
| `codex` | `<home>` |
| `pi` | `<home>/sessions` |

An entry under `[roots]` replaces the default for that harness. Use an absolute path, a list of
paths or `[]` to exclude the harness. Paths starting with `~/` expand against your account's home.
Slime Mold skips a harness with neither an explicit root nor a configured home. At least one
root is required.

After upgrading, omitted harnesses with configured homes become usage sources. To preserve an
exclusion, list the harness under `[roots]` with an empty list. For example, this excludes Pi
while keeping the other configured homes.

```toml
[roots]
pi = []
```

If `config.toml` is missing, you can use explicit roots alone. If the file exists but cannot be
read or parsed, name all four harnesses under `[roots]` with a path, a list of paths or `[]`.

`usage refresh --json` prints:

```json
{"event": "usage-refresh", "status": "ok", "day": "2026-12-30", "warnings": []}
```

**If Ringleader is not installed,** `usage refresh` exits `1` and leaves any saved report
untouched:

```text
slimemold usage refresh: ringleader (rl) is not installed
```

With `--json`, it prints `"reason": "ringleader_not_installed"`.

Where the numbers come from:

- `usage refresh` runs `rl usage daily --zone ZONE --day DAY --totals` once for one closed day, with
  `--source HARNESS exclusive ROOT` for each configured root. It never backfills missed days.
- Ringleader documents that output in
  [Usage analytics (`Daily totals JSON v1`)](https://github.com/nielsmadan/ringleader/blob/main/docs/tech/usage.md#daily-totals-json-v1---totals).
- Ringleader deduplicates counts so `input`, `output`, `cache_read` and `cache_write` do not overlap,
  and applies its own exclusion list. Slime Mold discards `rl`'s standard error and never puts
  session IDs, file paths or raw error text into the report, logs or history.
- `cost` is Ringleader's list-price estimate in USD, or `null` when unpriced (never `0` to mean
  unpriced). `cost_partial` is `true` when some tokens had no price or the cost is a floor.
- **Attribution:** Slime Mold matches `(harness, session_id)` — trying `session_id`,
  `root_session_id` and `parent_session_id` in order — against its own `launches/`,
  `attached-sessions/`, `child-runs/` and `dispatch.sqlite3` records. It never guesses from folder
  names or working directories.
  - Permanent agents get `agent = <name>`, `project = null`, and `group` from `[agent_groups]` or
    the agent's parent folder under `agents_dir`.
  - Spores get `agent = <dispatching lead>`, `project = <project>`, and
    `group = "spore"`.
  - Side sessions, forks and one-shot child runs (recorded in `child-runs/`) inherit the agent (or
    lead and project) they came from; sub-agents inherit from the session that started them.
  - Sessions with no matching record show `agent: null`, `project: null`, `group: null`.
- On the clock (`slimemold tick --as-clock --apply`), refreshes run detached after `at` (and again
  after `recheck_at` if set) if yesterday is missing or has a source gap. The `usage.lock` file allows
  one refresh at a time. The clock retries yesterday at most three times per slot per day, waiting
  an hour between attempts (including across the `recheck_at` boundary). Missed days and DST
  fall-back repeats are not re-read.

See [Daily token-usage report schema](../usage-report-schema.md) for the full JSON contract.

### Subscription pacing in full

Before `pace.toml` exists, `slimemold pace` prints:

```text
Configure subscriptions in /Users/you/.config/slimemold/pace.toml with provider and account (ID). Supported providers supply window defaults; other providers need weekly or monthly.
```

Full three-subscription example matching the worked example above:

```toml
command = ["rl", "usage", "limits", "--json"]
zone = "UTC"
day_start = "05:00"
max_age_minutes = 60
alert_after_minutes = 60

[subscriptions.anthropic]
provider = "claude"
account = "account-1"
weekly = "weekly"
short = "five-hour"
short_limit = 90
slow = 0
stop = -14
surplus = 20
surplus_end = 15

[subscriptions.openai]
provider = "codex"
account = "account-2"
weekly = "codex:*"
short = "codex:*"

[subscriptions.google]
provider = "antigravity"
account = "account-3"
weekly = "gemini-weekly"
short = "gemini-5h"
```

When no window keys are specified, the defaults are `claude`: `weekly = "seven_day"`;
`codex`: `weekly = "codex:*"`, `short = "codex:*"`; `antigravity`:
`weekly = "gemini-weekly"`, `short = "gemini-5h"`; and `opencode-go`:
`weekly = "weekly"`, `monthly = "monthly"`, `short = "rolling"`. Specifying any window
key uses only the explicitly configured windows, so existing subsets and overrides keep their behavior.
To customize one window, spell out the entire desired subset: for example, to change Antigravity's
weekly window while keeping its default short window, specify `weekly = "3p-weekly"` and
`short = "gemini-5h"` together.

Window and calculation rules:

- A **weekly** window has 7 days, starting 7 days before `resets_at`. A **monthly** window runs
  from one calendar month before `resets_at` in UTC (clamped to the end of shorter months, so 28 to
  31 days).
- If both `weekly` and `monthly` are configured, the tighter window supplies `used`, `room` and
  `resets_at` (a full 100% window wins, and the later reset wins if both are full), and the stricter
  level counts. When `monthly` is configured, `slimemold pace` also names the deciding window
  (`weekly` or `monthly`).
- **Reserve:** optional `reserve` per subscription (percent, `0` to below `100`) keeps that much of
  each measured window for other uses. A window at `100 - reserve` percent used or more is at its
  reserve until its reset: while any of its windows is, `dispatch --level` starts nothing on the
  subscription, with `--priority high` neither, and `slimemold pace` shows `reserve until <time>`
  (`reserve_until` in `--json`). The reserve changes no level, notice or nightly move. With the
  defaults (`slow = 0`, `stop = -14`), `slow` starts as soon as you spend today's share, and `stop`
  lets you borrow up to 14 points (roughly one day of a seven-day week) from later days; raise
  `slow` and `stop` above `0` to keep a margin inside today's share that `--priority high` can still
  spend. A pin wins over the reserve, and an unknown figure holds nothing.
- **Short window:** optional `short` marks the subscription full until that window's reset once
  `used_percent >= short_limit` (default `90`). A missing or unreadable short window leaves the
  weekly or monthly figure usable and the short window clear.
- **Surplus:** turns on at `room >= surplus`, stays on while `room >= surplus_end`, and turns off
  below `surplus_end` (or if the level is no longer `ok`, the reading is missing/stale/incomplete,
  or the short window is full). `surplus_end` defaults to `surplus` and cannot exceed it.
- **Use up:** with a `[use_up]` table, a weekly or monthly window that resets within `hours` no
  longer follows its share. It is `ok` while less than `100 - leave` percent is used, and `stop` from
  there until the reset:

  ```toml
  [use_up]
  hours = 6
  leave = 1
  ```

  With both windows configured, the stricter level still counts, and its window supplies `used`,
  `room` and `resets_at`. Pins, a full short window and a window at 100% work as before. While the
  window that supplies `used` is being used up at level `ok`, without a pin, `slimemold pace` shows
  `use up` (`use_up` in `--json`), `dispatch --level` takes the subscription before every other one
  that fits (the earliest reset first), and the nightly move leaves its agents where they are. This
  also holds for a reading older than `max_age_minutes` from before the same reset: the level is
  `unknown` as usual.

  From `100 - leave` percent until the reset, `dispatch --level` starts nothing on the subscription,
  not even with `--priority high`, and a refusal names it
  (`anthropic: 1% kept until the reset in 2 h`). One window at its rest is enough for that. Running
  work can go past `leave`. In those hours the window's `reserve` gives way to `leave`; the other
  window's reserve still holds until its own reset. With `[move]` enabled, automatic outages still
  trigger at `[move].out_at` (default `99%`), so to leave less than `100 - out_at` percent before
  a reset, raise `out_at`.
- `weekly`, `monthly` and `short` match window keys in `data.windows` (exact key, or prefix ending
  in `*`). Wildcard keys select the unique match by duration: `weekly` takes `duration_minutes`
  equal to `10080` (7 days); `monthly` takes `null` or `40320`–`44640` (28–31 days); `short` takes
  `1`–`1439`, or `null` only when named by its exact key. `weekly`, `monthly` and `short` cannot
  repeat the same exact key unless it ends in `*`.
- Ringleader documents `rl usage limits --json` in
  [JSON contract (`usage_limits`)](https://github.com/nielsmadan/ringleader/blob/main/docs/tech/json-contract.md#usage_limits).
  The clock service (`slimemold tick --as-clock --apply`) runs `command` once per tick (5-second
  timeout, 1 MiB output limit) and saves readings and pins to `pace.json` under `pace.lock`.
  `slimemold pace` only reads `pace.json` and never runs `command`.

Captured three-subscription output for the worked example:

```text
anthropic  ok  surplus  28% used  +29.1 points  resets 2027-01-04 05:00  0m 1s old
openai  slow  63% used  -5.9 points  resets 2027-01-04 05:00  0m 1s old
google  stop  75% used  -17.9 points  resets 2027-01-04 05:00  0m 1s old  short window full until 2026-12-31 21:25
```

With `--json` (the same list appears in `slimemold work --json`):

```json
{"schema_version": 1, "generated_at": 1798741521, "subscriptions": [{"subscription": "anthropic", "level": "ok", "known": true, "used": 28.0, "room": 29.142857142857146, "resets_at": 1799038800, "fetched_at": 1798741520, "full_until": null, "pinned_until": null, "window": "weekly", "surplus": true, "use_up": false, "reserve_until": null}, {"subscription": "openai", "level": "slow", "known": true, "used": 63.0, "room": -5.857142857142854, "resets_at": 1799038800, "fetched_at": 1798741520, "full_until": null, "pinned_until": null, "window": "weekly", "surplus": false, "use_up": false, "reserve_until": null}, {"subscription": "google", "level": "stop", "known": true, "used": 75.0, "room": -17.857142857142854, "resets_at": 1799038800, "fetched_at": 1798741520, "full_until": 1798752320, "pinned_until": null, "window": "weekly", "surplus": false, "use_up": false, "reserve_until": null}]}
```

In `pace --json`, `surplus` is a boolean and `level` stays `"ok"`. When `known` is `false`, `level`
still carries the last level (or `"ok"` if no reading has arrived yet); always check `known` first.
A pin takes precedence over an `unknown` figure too, so pinning a subscription to `stop` holds it
back even while readings are missing. Captured `pin` and `unpin` output with the three-subscription
example above:

```text
openai  pinned stop until 2027-01-01 12:00  63% used  -5.9 points  resets 2027-01-04 05:00  0m 2s old
openai  slow  63% used  -5.9 points  resets 2027-01-04 05:00  0m 3s old
```

Dispatch refusal behavior:

- When every available (not out, not full) subscription for a requested level is at `slow` or `stop`
  and you do not pass `--priority high`, `slimemold dispatch` refuses with exit `3` and prints:

  ```text
  slimemold dispatch: all available subscriptions are at slow or stop. Try again at <TIME> or use --priority high
  ```

- With `--priority high` in that situation, Slime Mold picks the available subscription with the
  most room (across both `slow` and `stop`).
- If every subscription is out, has a full short window, has reached its `[use_up]` rest or is at
  its `reserve`, `slimemold dispatch` refuses with exit `3` even with `--priority high` and says when
  the earliest one opens again, naming what each one keeps
  (`openai: 1% kept until the reset in 2 h`, `google: 5% reserve kept until the reset in 30 h`).

### Notices and nightly moves in full

```toml
[notices]
slow = "Work on normal or high priority tasks, or assist others."
stop = "Work on high priority tasks only and pass assistance to others when possible."
ok = "Resume work at any priority."
exempt = ["gardener"]
skip_at_stop = ["monitor-example"]
```

- Agents that start while already at `slow` or `stop` are told on the first tick that sees them;
  agents that start at `ok` are told on their first change.
- Messages are sent through Bellhop when the session is idle, only to agents on the recipient list.
- `exempt` agents receive no notices and no `skip_at_stop` holds.
- `skip_at_stop` defers scheduled `launch` slots when the latest provider recorded for that agent
  in `provider-out.engines.json` (updated during renders) is at a known (or pinned) `stop`.
- A paused clock sends no notices. Transitions are saved in `pace-notices.json` in the clock state
  directory.

```toml
[move]
at = "03:50"
latest = "05:00"
leave = 0
back = 5
stay = []
out_at = 99
```

- Between `at` and `latest` (in `zone`; `at` and `latest` must differ), the first applied tick
  computes **room after the coming day's share** for each subscription (capped at 100% on the last
  day; tighter window wins when both weekly and monthly are set; pins and short windows are ignored).
- An agent whose home subscription is at `leave` points or less moves to an open provider. A
  provider is open when its room is both positive and above `leave`; moves are distributed
  proportionally to room. An agent already away leaves a place that is no longer open if another
  eligible provider is open; otherwise it stays. A negative `leave` still requires positive room.
- It returns home once its home subscription reaches `back` points or more (`back` must be greater
  than both `0` and `leave`).
- Agents listed in `stay` stay home (or return home if their provider is open).
- Nightly moves change only the Bellhop start entry for the next start; they interrupt no running
  session.
- `slimemold pace move` is read-only and prints `The nightly move is off.` without `[move]`. It
  needs `provider-out.sides.json` (created by `slimemold sync`). With `[move]` enabled on the
  worked example:

  ```text
  Room after the coming day's share
    anthropic  +43.4 points
    openai  +8.4 points
    google  -3.6 points
  No agent would change.
  ```

  Add `--json` for the machine-readable decision.
- **Automatic outages at `out_at` (default `99%`, changed from `100%`):** with `[move]` configured,
  the clock automatically records an outage (recorded by `slimemold-clock`) whenever a
  subscription's weekly or monthly window reaches `out_at` percent used (above `0`, up to `100`),
  lasting until that window's reset. Leaving the default at `99%` keeps a small margin so running
  agents can still save, exit and restart on another provider; set `out_at = 100` for the previous
  default. It sends the ordinary `provider out` notices **without** `--force`, one group per tick.
  While the outage is active, new spore dispatches and `spore start` refuse the subscription at
  every priority (including `--priority high`). If you end an automatic outage early with
  `provider back NAME --yes`, the clock holds off re-triggering until usage drops below `out_at`
  or the reset time changes, so a reading moving from `99%` to `100%` keeps the hold in place.
  `out_at` always applies, including during `[use_up]`: to leave less than `100 - out_at` percent
  before a reset, set `out_at` higher. For a subscription with both a weekly and a monthly window,
  `full` checks the combined standing, so if the other window hides one at `out_at`, the outage
  comes at `100%` as before.

### Provider failover in full

Rules for `strengths.toml`:

- Row names are yours, and their order does not matter. Every row must name the same set of
  providers, or `slimemold sync` refuses the file.
- Every agent program named in a row needs a `[homes]` entry in `config.toml` (and its own table,
  login and hooks in `launcher.toml`), so Bellhop can still reach a session started on another
  provider.
- An agent's provider follows from its agent program: `anthropic` for `claude`, `openai` for
  `codex`, `google` for `antigravity`, and for `pi` the prefix before the first `/` in `model`.
- An agent matches the row that holds its `model` on its own provider (`effort` breaks ties when two
  rows share the same model). Or set `strength = "light"` in `agent.toml` to name a row directly.
- Without `strengths.toml`, every agent of an out provider waits. If an agent matches no row, `sync`
  warns:

  ```text
  Synced 1 agents: gardener
  No single row of strengths.toml fits: gardener. They wait when their provider is out; name a row with `strength` in agent.toml.
  ```

What waits and what moves:

- **Agents with a matching row** move to an open provider in their row. If an agent already has a
  nightly place on an open provider, it keeps that place. Displaced agents are shared evenly across
  the open providers (both within each row and overall, give or take one).
- **Agents with no matching row** (or when every provider in their row is out) **wait**: `sync`
  writes their Bellhop entry without a command (and with `unavailable` on Bellhop 0.6.0 or newer) so
  nothing can start them. Bellhop keeps messages sent to them; the clock defers their slots; nudge,
  poll, resource findings and unreached-message recovery hold messages meant for them; `restart`
  (even with `--force`) leaves them alone. A running session of a waiting agent is **left alone**
  until its turn ends; only a full fleet shutdown asks it to exit.
- **Dispatched spores** skip the out provider. If a provider goes out between `dispatch` and
  `spore start`, `spore start` refuses the saved profile and tells you to dispatch again under a new
  task key. Already-running spores keep going.

`slimemold provider status --json` prints:

```json
{"schema_version": 1, "out": [], "not_started_yet": [], "affected_agents": [], "profiles": {"refused": [], "usable": ["claude-low"]}}
```

What `provider out --yes` and `provider back --yes` do:

- `--until` is local time (`YYYY-MM-DD HH:MM`) and must lie in the future.
- Both refuse (exit `2`) if definitions, prompts, `strengths.toml` or `config.toml` changed since
  the last `slimemold sync`. Run `slimemold sync` first.
- While starts are paused, entries are updated and nobody is asked to exit or started.
- Running sessions on an out provider (that are on the recipient list and are not the calling
  session) are asked to save and exit, a few at a time, then restarted in their new place. Agents
  that change without being on an out provider switch at their next start.
- A session still running after 270 seconds is left alone. If it exits within the next half hour, the
  clock starts it in its new place.
- Because a stuck group takes about five minutes, an agent running `provider out` should run it as a
  background job of its own session — **never** detached (`nohup … &`), or the command can no longer
  identify and spare the calling session.
- Both commands are safe to repeat after an interruption: repeating finishes the remaining work and
  never asks the same session twice. Calling `provider out` again with a new `--until` updates the
  time.
- **Pi sessions** can serve multiple providers, so Slime Mold tracks which provider each agent's
  Bellhop entry named in `provider-out.engines.json` beside `config.toml`. If a Pi session started
  before that file existed or within 10 seconds of a change, `provider out` names it with the
  `slimemold restart` command instead of asking it to exit.

**Ending a session that does not answer (`--force`):** add `--force` to `provider out --yes` or
`provider back --yes` only when you accept losing unsaved work. After 270 seconds, `--force` closes
the tmux pane of a Claude Code, Codex or Antigravity session that was asked in this run and has had
its notice for at least 60 seconds (never Pi sessions, waiting agents, the calling session, or agents
outside the recipient list). Bellhop must also have found the exit notice in the session's
transcript; if the notice was never seen there, the session is left alone and output names
`slimemold restart <agent> --apply --force-unseen`. From your own shell (where no calling agent
session is found), `--force` refuses unless you pass `--no-session` — which spares nobody, not even a
calling session.

How agents come back:

- When the outage time passes, spore profiles become usable immediately.
- On the next `slimemold tick --as-clock --apply` (using `provider-out.sides.json`, so changed or
  broken definitions are not applied unseen), Slime Mold puts Bellhop entries back and records
  `provider-return` events in `slimemold log`.
- Agents running on another provider keep working and switch back at their next start (such as a
  daily restart).
- Waiting agents start right away if Bellhop has messages waiting for them (or if Bellhop does not
  report counts and the agent has no schedule); otherwise they wait for their next scheduled time.
- A failed start is retried on each tick (or within 30 minutes if Bellhop accepted and failed it).
- `provider back NAME --yes` does the same early and also starts waiting agents immediately. Any
  agent that could not start stays listed in `provider status` under `not_started_yet` until a repeat
  succeeds.

### Troubleshooting and rollback in full

`slimemold usage report --json` states and warnings:

| `status` | `warnings` | What it means and what to do |
| --- | --- | --- |
| `stale` | `snapshot_stale` | Valid saved history, but yesterday in `zone` has not been refreshed yet. Check whether the clock ran after `at`, or run `slimemold usage refresh`. |
| `missing` | `snapshot_missing` | No saved report exists, all days aged past 30 days, or `zone` changed (changing `zone` drops prior days). Run `slimemold usage refresh`. |
| `paused` | `snapshot_paused` | `paused = true` in `usage.toml`, or (with `--as-clock`) the service pause marker is active or unreadable, or policy is unavailable. Saved data is untouched. |
| `unconfigured` | `snapshot_unconfigured` | `usage.toml` does not exist beside `config.toml`. Create it (step 1). |
| `unreadable` | `snapshot_unreadable` | `usage.toml` (including a dangling symlink) or `usage-report.json` could not be read or validated. Fix `usage.toml`; a bad `usage-report.json` is moved aside to `usage-report.unreadable.json` on the next refresh that succeeds in reading `rl`, projecting the day and saving the report (`prior_report_archived`), even if that refresh has `coverage_partial` or `attribution_incomplete`. |

Other `usage report` warnings:

- `coverage_partial`: at least one `(day, harness)` has `complete: false`. Check `coverage[].reason`:
  `missing_usage` means some responses had no native token counts (totals are kept);
  `source_changed` and `source_unavailable` mean a source gap occurred. On a source gap, Slime Mold
  keeps an earlier clean read for that agent program and day; if both reads had source gaps, it
  keeps the latest coverage and whichever rows have the higher token total (the new rows on a tie).
- `attribution_incomplete`: a launch, attached-session, child-run or dispatch record could not be
  read during refresh; token totals are still saved.
- `prior_report_archived`: an unreadable prior report was moved aside to `usage-report.unreadable.json`.
  Cleared by the next clean refresh.

Example `stale` output (only `2026-12-29` saved when yesterday is `2026-12-30`):

```json
{"schema_version": 1, "status": "stale", "generated_at": 1798741545, "zone": "UTC", "days": ["2026-12-29"], "warnings": ["snapshot_stale"], "rows": [{"day": "2026-12-29", "agent": null, "group": null, "project": null, "harness": "claude", "model": "claude-haiku-example", "input": 12000, "output": 3400, "cache_read": 45000, "cache_write": 2000, "cost": 0.042, "cost_partial": false}], "coverage": [{"day": "2026-12-29", "harness": "claude", "complete": true, "reason": null, "excluded_sessions": 0}]}
```

`usage refresh` failure `reason` codes: `ringleader_not_installed`, `ringleader_timeout`,
`ringleader_output_limit`, `ringleader_failed`, `ringleader_malformed`,
`ringleader_totals_unsupported`, `config_unreadable`, `report_write_failed`,
`schedule_state_write_failed`, `schedule_state_unreadable`, `invalid_day`, `policy_unavailable`,
`install_unavailable` and `invalid_args`.

Stale or missing `pace` readings:

```text
anthropic  unknown (last slow)  63% used  resets 2027-01-04 05:00  70m 0s old
openai  unknown
google  unknown
```

- A failed `command`, invalid JSON, or missing figure leaves the last reading in place.
- Within `max_age_minutes` for one reset time, Slime Mold uses the **highest** percentage seen, so a
  lower redraw takes effect only after the higher figure ages out. Percentages above 100 count as 100.
- When `known` is `false`, `room` is `null`, the last level alone never counts as `stop`, notices
  and scheduled launch holds wait, and `slimemold dispatch` treats an unpinned unknown subscription
  as usable.
- When both `weekly` and `monthly` are set and one is unknown: if the known window is `slow`,
  `stop` or `100%`, that window still counts; if it is `ok`, the subscription is `unknown` so an
  unreadable window never looks like free room.
- When a saved reset time passes, a **weekly** window starts at `0%` used and `ok` until a new
  reading arrives; a **monthly** window bridges at most `max_age_minutes` past its reset and does not
  clear an open unknown-figure alert.
- After `alert_after_minutes` (must be `>= max_age_minutes`), the clock sends one alert to the alert
  room and waits for a known reading before alerting again.
- A damaged `pace.json` is reported by the clock and started afresh (losing any pins inside it).
- To recover: run `command` (`rl usage limits --json`) by hand to verify it exits cleanly and
  contains your configured `provider`, `account.id` and window keys; verify `max_age_minutes` and the
  clock service; or use `slimemold pace pin` while readings are broken.

Failover state file errors:

- **`provider-out.json` unreadable:** `sync` changes nothing and no agent, spore or job session starts. Fix the
  file, or delete it and run `slimemold sync` right away to restore agents to their nightly places
  or own engines.
- **`provider-out.sides.json` missing or damaged:** the clock cannot put agents back automatically
  and fails (at most one alert per half hour). Run `slimemold sync` to rebuild it.
- **`pace.toml` unreadable:** `sync` warns that it kept nightly places and `provider back` prints
  that it could not record its hold. Fix `pace.toml`.
- **`pace-move.json` unreadable:** both `sync` and `provider back --yes` exit `1`. Fix or remove
  `pace-move.json` and run `slimemold sync`.
- **Rolling back to an older Slime Mold or Bellhop:** see
  [Updating and rolling back](updating-and-rolling-back.md#4-before-going-back-over-several-versions)
  before downgrading.

### Configuration and command facts

#### `usage.toml`

| Key | Needed | Default | What it sets |
| --- | --- | --- | --- |
| `at` | yes | — | `HH:MM` in `zone` when yesterday's refresh becomes due |
| `recheck_at` | no | off | Later `HH:MM` in `zone` (strictly after `at`) for one second refresh of yesterday |
| `zone` | no | `"UTC"` | IANA time zone for day boundaries |
| `[roots]` | if no homes are configured | From `[homes]` in `config.toml` | One path or a list per harness. Use `[]` to exclude a harness. |
| `paused` | no | `false` | Stops refreshes and reports `status: "paused"` |
| `timeout_seconds` | no | `300` | Integer `1`–`1800` limit for `rl` |
| `max_output_bytes` | no | `268435456` (256 MiB) | Integer `1 MiB`–`512 MiB` limit for `rl` stdout |
| `ringleader` | no | `"rl"` | Command name, `~/…`, or absolute path |
| `[agent_groups]` | no | `{}` | Exact permanent agent name to printable display label (max 64 chars, not `"spore"` or spore handle) |

#### `pace.toml`

| Section and key | Needed | Default | What it sets |
| --- | --- | --- | --- |
| `command` | no | `["rl", "usage", "limits", "--json"]` | Command list returning `version: 1`, `kind: "usage_limits"`, `results` (5 s, 1 MiB limit) |
| `zone` | no | `"UTC"` | IANA time zone for day boundaries, pins and notices |
| `day_start` | no | `"05:00"` | Local `HH:MM` when each pacing day begins |
| `max_age_minutes` | no | `60` | Positive integer; readings older than this are unknown |
| `alert_after_minutes` | no | `max_age_minutes` | Integer `>= max_age_minutes` before sending an unknown-figure alert |
| `[subscriptions.NAME]` | yes (at least one) | — | `NAME` matches `strengths.toml` and `spores/levels.toml` |
| `provider`, `account` | yes | — | Match `provider` and `account.id` in `rl usage limits --json` |
| `weekly`, `monthly` | at least one for custom windows or unsupported providers | provider-dependent | Window key or prefix ending in `*` (weekly: 10080 min; monthly: `null` or 28–31 days); `weekly`, `monthly` and `short` cannot repeat the same exact key unless it ends in `*` |
| `short` | no | provider-dependent | Short window key or prefix ending in `*` (`1`–`1439` min, or `null` for exact key) |
| `short_limit` | no | `90` | `0`–`100`; short window counts as full at or above this percent (requires `short`) |
| `slow`, `stop` | no | `0`, `-14` | Room thresholds in percentage points (`stop <= slow`) |
| `surplus`, `surplus_end` | no | off, `surplus` | Room thresholds to enter and stay in surplus (`surplus_end <= surplus`; requires `surplus`) |
| `reserve` | no | off | Percent of each weekly or monthly window kept for other uses (`0` to below `100`); from `100 - reserve` percent used until the reset, dispatch starts nothing on the subscription |
| `[use_up]` | no | off | Uses up a window before its reset; needs both `hours` (above 0, below 24) and `leave` (percent to leave, 0 to below 100) |
| `[notices]` | no | off | Enables level-change notices; optional `slow`, `stop`, `ok` texts, `exempt` and `skip_at_stop` name lists |
| `[move]` | no | off | Enables nightly moves and automatic outages; defaults `at = "03:50"`, `latest = "05:00"`, `leave = 0`, `back = 5`, `stay = []`, `out_at = 99` (`at != latest`, `back > max(0, leave)`, `0 < out_at <= 100`; default `out_at` changed from `100` to `99`) |

#### `pace --json` fields

`schema_version` (`1`), `generated_at` (Unix seconds), and `subscriptions` (or `null` when
`pace.toml` is missing). Each item has:

`subscription`, `level` (`"ok"`, `"slow"`, `"stop"`), `known` (boolean), `used`, `room`,
`resets_at`, `fetched_at`, `full_until`, `pinned_until`, `reserve_until` (Unix seconds or `null`),
`window` (`"weekly"`, `"monthly"` or `null`), `surplus` (boolean), and `use_up` (boolean).
`reserve_until` is set while a window is at its `reserve`.

#### Commands and exit codes

| Command | Writes state? | Exit codes |
| --- | --- | --- |
| `slimemold usage report [--json] [--as-clock \| --config PATH --state-dir PATH]` | No | `0` for every report state; `1` on invalid arguments |
| `slimemold usage refresh [--as-clock \| --config PATH --state-dir PATH] [--day YYYY-MM-DD] [--json]` | Yes (`usage-report.json`, `usage.lock`; `usage-refresh.json` when `recheck_at` is set or scheduled; run history once checks pass, except on `paused`, `busy` or `unconfigured`) | `0` (`ok`, `partial`, `paused`, `busy`, `unconfigured`, `done`); `1` on error |
| `slimemold pace [--json] [--config PATH] [--state-dir PATH]` | No | `0`; `1` on error |
| `slimemold pace pin SUB {ok,slow,stop} --until 'YYYY-MM-DD HH:MM' [--config PATH] [--state-dir PATH]` | Yes (`pace.json`, `pace.lock`) | `0`; `1` on error |
| `slimemold pace unpin SUB [--config PATH] [--state-dir PATH]` | Yes (`pace.json`, `pace.lock`) | `0`; `1` on error |
| `slimemold pace move [--json] [--config PATH] [--state-dir PATH]` | No | `0`; `1` on error |
| `slimemold provider status [--config PATH] [--json]` | No | `0`; `1` on error |
| `slimemold provider out PROVIDER --until 'YYYY-MM-DD HH:MM' [--yes] [--force] [--no-session] [--json]` | Only with `--yes` (always uses account's real home/clock paths) | `0` done; `3` not all moved/started yet; `2` refused; `1` error; `130` interrupted |
| `slimemold provider back PROVIDER [--yes] [--force] [--no-session] [--json]` | Only with `--yes` (always uses account's real home/clock paths) | `0` done; `3` not all started yet; `2` refused; `1` error; `130` interrupted |

#### State files

| File | Where it lives | Purpose |
| --- | --- | --- |
| `usage-report.json`, `usage-report.unreadable.json`, `usage-refresh.json`, `usage.lock` | clock state directory | Saved daily usage report, archived unreadable report, schedule retry state, refresh lock |
| `pace.json`, `pace.lock`, `pace-notices.json` | clock state directory | Saved pace readings, pins and active surplus names; lock; sent notice transitions |
| `provider-out.json`, `provider-out.lock`, `provider-out.sides.json`, `provider-out.engines.json`, `pace-move.json` | beside `config.toml` | Active outages and moved/waiting agents; lock; saved entries for automatic return; Pi provider history; nightly move state and automatic-outage holds |

## Where to go next

- [Daily token-usage report schema](../usage-report-schema.md): complete JSON contract, attribution
  details and fixed `coverage[].reason` vocabulary.
- [Commands](commands.md) and [Configuration files](configuration-files.md): options, exit codes
  and complete file rules.
- [All guides](README.md): the full list of user guides.
