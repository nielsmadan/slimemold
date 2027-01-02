# Tasks and open work

> [!WARNING]
> Slime Mold is pre-alpha. It runs on one Mac today, and commands, files and formats change without
> notice. Follow this page to try it out, not to depend on it.

At the end of this page you can print everything every agent has open and what waits for you,
connect your own task list with a short standalone script (no task program of ours required), and
have agents told about waiting, ready and stalled tasks. The configuration stays in `~/first-fleet`
and `~/.config/slimemold/` until you remove it in [Undo](#undo).

The first half is a short guide. Every key, limit, waiting-list command, push check, trial-answer
contract and rollback note is in [In full](#in-full) below.

1. [See what every agent has open and what waits for you](#1-see-what-every-agent-has-open-and-what-waits-for-you)
2. [Connect your own task list](#2-connect-your-own-task-list)
3. [Have an agent told about waiting, ready and stalled tasks](#3-have-an-agent-told-about-waiting-ready-and-stalled-tasks)

**You need:**

- steps 1 to 6 of [Getting started](getting-started.md), with `~/first-fleet`, `slimemold` on your
  `PATH`, and `gardener` defined;
- for step 3 (notifying agents): `recipients.toml` installed from `rules/recipients.toml` (see
  [Schedules and the clock](schedules-and-the-clock.md#2-set-the-recipient-list)) listing every
  agent that may be messaged, and `~/.config/slimemold/poll.toml` (from
  [GitHub poll](github-poll.md)); for automatic sending, the clock service
  ([Schedules and the clock](schedules-and-the-clock.md#4-run-the-clock-as-a-service));
- for `waiting_for_maintainer` pull requests: a working GitHub poll or collector (see
  [What waits for the maintainer](#what-waits-for-the-maintainer)).

If `~/.config/slimemold` belongs to a fleet you depend on rather than the Getting started example,
do not overwrite its `work.toml`, `tasks.toml`, `ready-tasks.toml` or `stalled-tasks.toml`. Test in
a separate folder and pass `--config /path/to/config.toml` (for `work`) or `--config /path/to/poll.toml`
(for `poll`).

> [!NOTE]
> The outputs on this page were tried on macOS with Slime Mold `0.6.2+c0f6eb8c0251` in an empty
> throwaway home using the standalone `list-tasks` script shown below, with no `stagedoor` alert
> sender on `PATH`. These parts were **not** run:
>
> - `sources.workers` reporting `"ok"` (and live `workers` entries from `dispatch.sqlite3`);
> - `sources.sessions` reporting `"ok"` with Hooklinesinker installed;
> - `slimemold poll --apply` / `--as-clock --apply` sending real task DMs or `bellhop send --session-only`
>   wakes to live agents;
> - `ready-tasks.toml` and `stalled-tasks.toml` firing after their full absence/idle wait times
>   (their DM bodies were checked against the code in `src/slimemold/reviews/`);
> - `waiting collect` against the real GitHub API, `waiting serve`, `waiting answer`,
>   `waiting.toml` name matching, and `text_command` push extraction against a live repository and
>   task writer.

## 1. See what every agent has open and what waits for you

`slimemold work --json` reads every configured source and prints one JSON document for all permanent
agents. It writes no state, takes no lock and sends nothing. It prints a single line; pipe it to
`python3 -m json.tool` to read it comfortably (note that the exit code is then `python3`'s rather
than `slimemold`'s). You run it at your terminal:

```sh
slimemold work --json | python3 -m json.tool
```

Before you configure a task list or run the GitHub poll, it still exits `0` and marks missing
sources explicitly (never as `0`):

```json
{
  "schema_version": 1,
  "generated_at": 1798744196,
  "stale_after_days": null,
  "warnings": [
    "No task source is configured.",
    "The pull request list could not be read."
  ],
  "sources": {
    "tasks": {"status": "unconfigured", "read_at": null},
    "pulls": {"status": "unreadable", "read_at": null},
    "workers": {"status": "ok", "read_at": 1798744196},
    "sessions": {"status": "ok", "read_at": 1798744196}
  },
  "owners": [
    {
      "name": "gardener",
      "group": null,
      "kind": "managed",
      "session": {"state": "not running", "since": null, "title": null},
      "counts": {
        "in_progress": null, "blocked": null, "for_maintainer": null,
        "pulls": null, "workers": 0, "stale": null
      },
      "tasks": [], "pulls": [], "workers": []
    }
  ],
  "unowned": {"count": null, "counts": {"in_progress": null, "blocked": null, "for_maintainer": null, "pulls": null, "workers": null, "stale": null}, "tasks": []},
  "projects": [],
  "waiting_for_maintainer": {
    "complete": false,
    "problems": ["The GitHub poll is not configured, so nothing is collected."],
    "items": [],
    "snoozed": []
  },
  "providers": {"status": "ok", "out": [], "moved": {}, "waiting": []},
  "subscriptions": null
}
```

How to read the top-level fields:

- **`sources`**: `tasks`, `pulls`, `workers`, and `sessions`. Each is `ok`, `unconfigured` (`tasks`
  only), or `unreadable`. Unavailable counts are `null`, never `0`.
- **`owners`**: every configured agent (plus `extra_owners` from `work.toml`), with its `session`,
  `counts`, open `tasks`, open/draft `pulls` and running `workers`.
- **`unowned`**: tasks with no owner or an owner not listed in `owners` (up to 50 shown).
- **`waiting_for_maintainer`**: pull requests and tasks waiting for you (`complete: false` means do
  not treat an empty list as "nothing waits").
- **`projects`**, **`providers`**, **`subscriptions`**: project-to-owner map, provider outages, and
  subscription pacing (from `pace.toml`, see [Usage and limits](usage-and-limits.md)).

## 2. Connect your own task list

Slime Mold does not require any specific task tracker. Any executable that prints one JSON object
with `schema_version: 1` works.

### What Slime Mold asks for and expects back

When Slime Mold runs `list_command`:

- **Environment:** direct execution (no shell), closed stdin, only `PATH`, `HOME` and `LANG`.
- **Limits:** 5 seconds, at most 1 MiB of UTF-8 stdout, at most 5,000 rows (`work.toml`).
- **Required shape:** an object with integer `"schema_version": 1` and a `"tasks"` array. Each task
  needs non-empty string `"uid"`, plus string `"key"` and `"title"`. Optional fields are `"state"`,
  `"project"`, `"updated"` (RFC 3339 with offset), `"fields"` (object), `"tags"` (array), and
  `"waits"` (array of `{"key", "title", "state"}`).

### Write a small task-list script

If you have no task program yet, create `~/first-fleet/bin`, save this script as
`~/first-fleet/bin/list-tasks`, and mark it executable. Called with no argument it prints every
open task (for `work.toml`). Called with `waiting` it prints only `ready` tasks (for `tasks.toml`
and `ready-tasks.toml`):

```sh
mkdir -p ~/first-fleet/bin
cat <<'EOF' > ~/first-fleet/bin/list-tasks
#!/usr/bin/env python3
import json
import sys

TASKS = [
    {
        "uid": "t1",
        "key": "GDN-1",
        "title": "Water the seed trays",
        "state": "doing",
        "project": "garden",
        "updated": "2026-12-29T09:00:00Z",
        "fields": {"assignee": "gardener", "priority": "normal", "area": "garden"},
        "tags": [],
        "waits": [],
    },
    {
        "uid": "t2",
        "key": "GDN-2",
        "title": "Order compost",
        "state": "blocked",
        "project": "garden",
        "updated": "2026-12-28T14:30:00Z",
        "fields": {"assignee": "gardener", "hold_reason": "waits for GDN-1"},
        "tags": ["for-maintainer", "decision"],
        "waits": [{"key": "GDN-1", "title": "Water the seed trays", "state": "doing"}],
    },
    {
        "uid": "t3",
        "key": "GDN-3",
        "title": "Label the herb pots",
        "state": "ready",
        "project": "garden",
        "updated": "2026-12-30T08:00:00Z",
        "fields": {"area": "garden"},
        "tags": ["labels"],
        "waits": [],
    },
]

selected = [t for t in TASKS if t["state"] == "ready"] if sys.argv[1:] == ["waiting"] else TASKS
print(json.dumps({"schema_version": 1, "tasks": selected}))
EOF
chmod 755 ~/first-fleet/bin/list-tasks
```

### Point `work.toml` at it

Create `~/.config/slimemold/work.toml`. Replace `/Users/you` with your home folder (`list_command`
runs directly without a shell, so `~` is **not** expanded):

```toml
list_command = ["/Users/you/first-fleet/bin/list-tasks"]
owner_field = "assignee"
hold_field = "hold_reason"
in_progress_states = ["doing"]
blocked_states = ["blocked"]
maintainer_tag = "for-maintainer"
decision_tag = "decision"
stale_after_days = 5

[projects]
garden = "gardener"
```

Run `slimemold work --json` again (you run this at your terminal). `sources.tasks` is now `ok`, and
`GDN-1` and `GDN-2` appear under `gardener` while `GDN-3` appears under `unowned` (shortened):

```json
{
  "sources": {"tasks": {"status": "ok", "read_at": 1798744242}, "...": "..."},
  "owners": [
    {
      "name": "gardener",
      "counts": {"in_progress": 1, "blocked": 1, "for_maintainer": null, "pulls": null, "workers": null, "stale": 0},
      "tasks": [
        {"key": "GDN-1", "title": "Water the seed trays", "state": "doing", "phase": "in_progress", "hold_reason": null, "for_maintainer": false, "stale": false, "waits_for": [], "project": "garden"},
        {"key": "GDN-2", "title": "Order compost", "state": "blocked", "phase": "blocked", "hold_reason": "waits for GDN-1", "for_maintainer": true, "stale": false, "waits_for": [{"key": "GDN-1", "title": "Water the seed trays", "state": "doing"}], "project": "garden"}
      ]
    }
  ],
  "unowned": {
    "count": 1,
    "tasks": [{"key": "GDN-3", "title": "Label the herb pots", "state": "ready", "phase": "other", "for_maintainer": false, "stale": false, "project": "garden"}]
  },
  "projects": [{"name": "garden", "owner": "gardener", "repos": []}]
}
```

Once `poll.toml` exists (from [GitHub poll](github-poll.md)), `projects[].repos` lists
`["owner/garden"]`. Once `waiting.json` has also been collected (by `slimemold poll --apply` or
`slimemold waiting collect`), `waiting_for_maintainer` shows `GDN-2` (tagged `for-maintainer` and
`decision`):

```json
{
  "waiting_for_maintainer": {
    "complete": false,
    "problems": ["The pull request list could not be read."],
    "items": [
      {
        "kind": "task",
        "key": "GDN-2",
        "title": "Order compost",
        "url": null,
        "owner": "gardener",
        "since": "2026-12-31T19:17:42Z",
        "reason": "waits for GDN-1",
        "needs": "decision",
        "pull_state": null
      }
    ],
    "snoozed": []
  }
}
```

`counts.for_maintainer` stays `null` here because the pull request list (`pulls.json`) is still
missing: it counts tagged tasks plus pull requests waiting for `maintainer`, so it is `null`
whenever either `tasks` or `pulls` is unreadable.

**If `sources.tasks.status` is `unreadable`,** check that `list_command` uses an absolute path, is
executable, exits `0` within 5 seconds, and prints valid UTF-8 JSON with integer `schema_version: 1`.
Test it directly with `</dev/null` to match how Slime Mold invokes it.

## 3. Have an agent told about waiting, ready and stalled tasks

Three optional files beside `poll.toml` tell agents about tasks during `slimemold poll`. All three
only message agents on your recipient list, installed from `rules/recipients.toml` (see
[Set the recipient list](schedules-and-the-clock.md#2-set-the-recipient-list); do not write
`recipients.toml` by hand, or it gets in the way of `slimemold sync --rules-commit`). Without an
installed recipient list, `slimemold poll` silently omits `task-pickup` preview lines (and
`--apply` logs `recipient-removed`).

> [!IMPORTANT]
> Both preview (`slimemold poll`) and `--apply` run `list_command` as the account that runs the
> poll. Treat `tasks.toml` and `ready-tasks.toml` like code and configure read-only commands.

### Waiting tasks (`tasks.toml`)

Create `~/.config/slimemold/tasks.toml` (all five keys are required; replace `/Users/you`). Pass
`"waiting"` so `list-tasks` returns only `ready` tasks, since `tasks.toml` does not filter by
`state`:

```toml
list_command = ["/Users/you/first-fleet/bin/list-tasks", "waiting"]
area_field = "area"
triage_recipient = "gardener"
allowed_tags = ["labels"]

[recipients]
garden = "gardener"
```

Preview with `slimemold poll` (with `poll.toml` and a token configured; you run this at your
terminal). It prints:

```json
{"event": "poll", "status": "preview", "kind": "task-pickup", "to": ["gardener"], "text": "Tasks waiting to be taken:\n- GDN-3 [labels]", "at": 1798744663}
```

With `--apply`, `gardener` receives that `text` as a Callboard DM (up to 15 tasks per batch; only
tags listed in `allowed_tags` appear).

### Ready tasks (`ready-tasks.toml`)

Create `~/.config/slimemold/ready-tasks.toml` to wake an absent owner after `absent_minutes`, or
notify a running owner once when a linked task's last prerequisite clears (replace `/Users/you`):

```toml
list_command = ["/Users/you/first-fleet/bin/list-tasks", "waiting"]
owner_field = "assignee"
absent_minutes = 10
```

Your `list_command` decides which tasks are eligible, and each task needs an owner in `owner_field`
(so `GDN-3` above, which has no `assignee`, would not trigger a wake). A fresh preview prints
nothing until an owner has been observed absent for `absent_minutes` (or a linked task newly clears
while its owner runs). When sent, the two DMs look like this:

```text
From the clock: these tasks are ready for you to start.
- GDN-5
```

```text
From the clock: these tasks have no outstanding prerequisites and are ready to start.
- GDN-4
```

### Stalled tasks (`stalled-tasks.toml`)

Create `~/.config/slimemold/stalled-tasks.toml` to nudge owners about in-progress tasks that have
not been updated and whose owner has been idle for `quiet_hours`:

```toml
quiet_hours = 12
```

This rule reuses `work.toml` beside your sync config (`config.toml`). It prints nothing until both
the task's `updated` time and the owner's idle (or absent) time reach `quiet_hours`. When sent:

```text
From the clock: these tasks are in progress and have not been updated recently.
- GDN-1: last updated 26 hours ago
For each task, continue it, mark it blocked with the reason, or close it.
```

## Undo

Remove only the files you created for this page. Do not delete `poll.toml`, `recipients.toml`, or
any script you already used before (you run this at your terminal):

```sh
rm -f ~/.config/slimemold/work.toml ~/.config/slimemold/tasks.toml ~/.config/slimemold/ready-tasks.toml ~/.config/slimemold/stalled-tasks.toml
rm -f ~/first-fleet/bin/list-tasks
```

State files under `~/.local/state/slimemold/clock/` (`poll-tasks.json`, `poll-tasks-read`,
`poll-ready-tasks.json`, `poll-ready-tasks-free.json`, `poll-stalled-tasks.json`, `waiting.json`,
`waiting-snoozes.json`, `waiting-pushed.json`, `waiting-answers.json` and their locks) stay in
place if you re-enable these rules later.

## In full

### `slimemold work --json`

| Option | Meaning |
| --- | --- |
| `--json` | print one JSON document (always on) |
| `--as-clock` | read the clock's own config and state |
| `--config FILE` | sync config, with `poll.toml`, `work.toml`, `pace.toml` and `stale-pulls.toml` beside it (interactive only) |
| `--state-dir DIR` | clock state directory (`pulls.json`, `parked.json`, `dispatch.sqlite3`, `waiting.json`) |

- Exits `0` even when sources are missing or unreadable; exits `1` on stderr when the sync config or
  agent definitions cannot be read, or when `--as-clock` is combined with another location.
- If the clock's LaunchAgent cannot be found or read under `--as-clock`, `warnings` says so.
- Text limits: titles, project names and `waits_for` fields are cut to 140 characters; `hold_reason`
  to 1,000. `link` is never cut or cleaned (`null` if empty, non-text, > 500 chars, or containing
  whitespace/unprintable/control/direction/invisible chars). Check a `link` before opening it.
- Top-level `projects`: entries of `[projects]` in `work.toml` in order (`repos` comes from
  `poll.toml`: `[]` when absent or no repo matches, `null` when `poll.toml` cannot be read), each
  with `waiting_count`, `waiting_complete` (`false` when `waiting_for_maintainer.complete` is
  `false`, `sources.tasks` is not `ok`, or `repos` is `null`), and `counts` (`in_progress`,
  `blocked`, `not_started`, `by_state`; all `null` when `sources.tasks` is not `ok`).
- Top-level `providers`: `{ status, out, moved, waiting }`, plus `nightly` when nightly places are
  present (`unreadable` with `null` fields on error).
- Top-level `subscriptions`: same payload as `slimemold pace --json` (`null` without `pace.toml`).

#### Sources

`sources.<name>.status` is `ok`, `unconfigured` (`tasks` only) or `unreadable`. When not `ok`, its
lists are `[]`, counts are `null` (never `0`), and `warnings` carries one fixed sentence (without
raw failure text). An unavailable session source gives `"session": null`.

| Source | Unreadable when | `read_at` |
| --- | --- | --- |
| `tasks` | `work.toml` unreadable, or command fails, times out, prints too much or wrong shape (`unconfigured` without `work.toml`) | time of the run |
| `pulls` | poll off, `poll.toml` unreadable, `pulls.json` missing/damaged, or no repo read yet | oldest `read_at` among repos |
| `workers` | `dispatch.sqlite3` damaged, > 64 MiB or changed during read, or processes cannot be listed (no store yet = no spores) | time of the run |
| `sessions` | Bellhop bindings unreadable, or session reporter fails / exits nonzero / wrong protocol | time of the run |

If some repositories were never read or cut short, `pulls` stays `ok` with one warning.

#### Owners and `unowned`

- `owners` lists every sync-config agent alphabetically, then `extra_owners` from `work.toml` (skips
  collisions with agent names, with one warning). `kind` is `managed` or `extra`; `group` is the
  parent folder name under `agents_dir` (or `null`).
- `session.state`: `working`, `idle`, `compacting`, `permission`, `not running`, or `unknown`.
  `since` is the reporter's `observedAt`.
- `tasks`: `phase` is `in_progress`, `blocked`, `other`, or `unknown`; `for_maintainer` checks
  `maintainer_tag`; `stale` is `true` once `updated_at` is >= `stale_after_days` old (blocked tasks
  with a hold reason are never stale); `step` is an integer from `step_field` or `null`; `waits_for`
  holds up to 20 unfinished tasks (`[]` for none, `null` if omitted); `pull_state` matches the
  task's GitHub PR `link` against `pulls.json`.
- `pulls`: the owner's `open` and `draft` rows from [Pull request list](github-poll.md#pull-request-list).
- `workers`: live spores (`starting`, `running`, `closing`); spores with no running
  processes are omitted.
- `counts`: `for_maintainer` counts tagged tasks plus PRs waiting for `maintainer` (tasks or pulls
  unreadable -> `null`).
- `unowned`: tasks with missing or unlisted owner (`count` is total; up to 50 rows shown, maintainer
  first, then blocked, then the rest; `pulls` and `workers` counts are `null`).

### `work.toml` in full

Only `list_command` is required. Unknown keys or a word in both state lists make the file
unreadable (a dangling symlink is unreadable, not unconfigured).

| Key | Needed | Meaning |
| --- | --- | --- |
| `list_command` | yes | argv list executed directly (closed stdin, `PATH`/`HOME`/`LANG`, 5 s, 1 MiB, 5,000 rows) |
| `owner_field`, `hold_field`, `link_field`, `step_field` | no | names inside each task's `fields` object |
| `in_progress_states`, `blocked_states` | no | lists of tracker `state` strings (disjoint) |
| `maintainer_tag` | no | tag marking tasks waiting for the maintainer |
| `decision_tag`, `parked_tag`, `confirm_tag`, `push_tag` | no | optional tags classifying `needs` (`parked`, `decision`, `confirm`, `action`) and push-only tasks |
| `asked_by_field`, `detail_field` | no | `fields` names for trial answers |
| `answer_command`, `answer_fallback` | no | writer command and fallback recipient for trial answers |
| `text_command` | no | prints one task's text for [Pushes](#pushes) |
| `stale_after_days` | no | integer day threshold for `stale` on tasks |
| `extra_owners` | no | non-agent owner names to include in `owners` |
| `[projects]` | no | maps task project name (<= 140 chars) to owner name |

JSON contract: `{"schema_version": 1, "tasks": [...]}` where each row requires non-empty `uid`,
string `key` and string `title`. Duplicate `uid` or one malformed row makes the entire list
unreadable. Optional `state`, `project`, `updated` (RFC 3339 with offset), `fields`, `tags` and
`waits` treat `null` as omitted. Before rolling back to an older build, remove any key that build
does not know (see [Updating and rolling back](updating-and-rolling-back.md#non-rule-rollback-checks)).

### What waits for the maintainer

`work --json`'s `waiting_for_maintainer` combines everything waiting for `maintainer` from
`poll.toml` (oldest first; items without `since` come last):

| `kind` | What it is | `since` |
| --- | --- | --- |
| `pull` | open, non-draft PR requesting `maintainer`'s review (any repo the token can see, excluding archived) plus every `pulls.json` row waiting for `maintainer`; in a watched repo, PRs with failing or running checks are left out until checks pass, while in an unwatched repo failing checks are kept with `reason: "checks fail; nobody is assigned"` (unknown or absent checks are kept) | last review request (`null` for team-only or unrequested) |
| `task` | task with `maintainer_tag` in any listed state | when first seen waiting |
| `wait` | task in `blocked_states`, without `maintainer_tag`, whose `hold_reason` contains a word from `waiting.toml` | when first seen waiting |

Optional `waiting.toml` beside `poll.toml` adds `wait` matching (whole word, case-insensitive):

```toml
maintainer_names = ["Pat", "the maintainer"]
```

- `needs`: `null` for pulls (and everywhere if none of `decision_tag`, `parked_tag`, `confirm_tag`
  is configured), else `parked` > `decision` > `confirm` > `action`.
- `group`: on each entry in `items[]`, one of `pull`, `decision`, `action`, `confirm`, or
  `on_hold` (`needs: "parked"`, or `kind: "task"` with `needs: null` whose matching tasks are all
  `blocked`). Top-level `counts` gives the count per group, and `waiting_count` gives the count
  excluding `on_hold`.
- `bot`: login on pull items opened by a GitHub `Bot` (remembered in `waiting.json`).
- `pull_state`: on `task` items matching a PR in `pulls.json`. Tasks whose `url` is a PR already in
  the list are hidden.
- `complete: false` (with `problems`) whenever a search, task list, names file, `pulls.json`, or
  snoozes file failed/truncated/exceeded 20 minutes or is missing, or when live `sources.tasks` is
  unavailable and any `kind: "task"` item has `needs: null`. An empty incomplete list never
  means nothing waits.

#### Rebuilding and snoozing the waiting list

| Command | Who runs it | Needs GitHub token | What it does |
| --- | --- | --- | --- |
| `slimemold waiting refresh` | you, or a view | no | writes a request in `waiting-requests/` and waits up to 28 s (exit `0` `refreshed`, exit `1` `pending` with `not-picked-up`/`still-running`, `refused`, `error`, exit `2` wrong args) |
| `slimemold waiting collect` | you (with tokens), or `waiting serve`'s wrapper | yes | rebuilds `waiting.json` directly under `waiting-collect.lock` (20 s deadline, exits `0` with `status: "busy"` when locked) without touching `poll.json` or sending DMs |
| `slimemold waiting serve [--exit-with-parent] -- <cmd> [args...]` | service manager, or `slimemold clock run` | wrapper supplies | watches `waiting-requests/` (~1 s interval) and runs `<cmd>` (40 s limit, closed stdin, retries after 5 s). Supervised automatically by `slimemold clock run` via `[jobs.waiting]` ([Configuration files](configuration-files.md#clock-servicetoml)) |
| `slimemold waiting snooze <key> --until <RFC3339>` | you, or a view | no | puts off an item (max 7 days ahead) in `waiting-snoozes.json` |
| `slimemold waiting unsnooze <key>` | you, or a view | no | brings back a snoozed item early |

All `waiting` subcommands accept `--as-clock`, `--config FILE` and `--state-dir DIR`. Snoozes end
automatically when `until` passes, `since` or `reason` changes, or the item leaves the list (on
complete reads only; operations share `waiting.lock` with the poll). `waiting-snoozes.json` is capped at 1 MiB. For a standalone `waiting serve` service under systemd:

```ini
[Service]
ExecStart=/usr/local/bin/slimemold waiting serve --as-clock -- /usr/local/bin/with-github-tokens /usr/local/bin/slimemold waiting collect --as-clock
Restart=always
RestartSec=1s
KillMode=mixed

[Install]
WantedBy=default.target
```

### Pushes

When a task with `maintainer_tag` carries a push line alone on its line and `text_command` is set in
`work.toml`, `waiting_for_maintainer` attaches structured `pushes` data:

```text
git -C ~/clones/project push git@github.com:owner/project.git 0123456789abcdef0123456789abcdef01234567:refs/heads/fix/ci
```

- `text_command` runs with the task's key as its last argument (closed stdin, `PATH`/`HOME`/`LANG`,
  2 s, 1 MiB), re-run only when `updated` changes (or every round without `updated`).
- Validation: clone must be absolute or `~/`, no `..` or option-like parts, full 40-hex commit,
  `refs/heads/<branch>`, no force push or zero commit, not the default branch (must be known from
  `poll.toml`). Duplicates collapse; max 20 pushes per task.
- `subjects` (max 20) and `files` (max 100) compare against the local clone's `origin` default
  branch without network, hooks or tokens (`"cut": true` when trimmed).
- An entry leaves `pushes` when GitHub shows the branch at that exact commit or `pulls.json` lists a
  PR with that head. If seen on GitHub before a PR exists, `poll --apply --as-clock` sends one
  Callboard DM to the task owner (or `answer_fallback`) on the recipient list.
- With `push_tag`, a task that asks for nothing else leaves the waiting list once all its pushes
  finish (kept if text unreadable, invalid push-like line, > 20 pushes, `decision_tag`/`confirm_tag`,
  or unknown/default branch).
- Tracked in `waiting-pushed.json` (kept >= 90 days) and `waiting.json`. Remove `push_tag` before
  rolling back. Check the clone path before running `command` in your shell: Git runs that clone's
  hooks and config.

### Answering a trial

On a `needs: "confirm"` task, `asked_by` names the requesting agent and `detail` holds the
instructions (collapsed plain text, max 1,000 chars). You (the maintainer) record the result at your
terminal (it never grants approval):

```sh
slimemold waiting answer P-12 --confirm
slimemold waiting answer P-13 --error < feedback.txt
```

- Reads up to 4,096 bytes of UTF-8 from stdin (empty on EOF/TTY); kept out of args, logs, messages
  and [run history](health-history-and-the-watchdog.md#2-what-happened).
- Exit `0` with `status: "answered"` (`id`, `outcome`, and for `--error`, `notification`: `sent`,
  `no-recipient`, `pending`, `recipient-removed`, `paused`, `restart-window`, `provider-out`,
  `provider-record-unreadable`, `sender-changed`).
- Exit `1` with `status: "refused"` (`unknown-key`, `not-confirm`, `list-unavailable`,
  `no-answer-command`, `text-too-long`, `invalid-utf8`) or `status: "error"` (`stdin-unreadable`,
  `answer-state-unavailable`, `answer-command-unavailable`, `answer-command-failed`,
  `answer-command-timeout`). Exit `2` on wrong arguments.
- `answer_command` runs under `waiting-answers.lock` (30 s deadline, `SIGKILL` to process group,
  `PATH`/`HOME`/`LANG` only, stdout/stderr discarded) with one JSON object on stdin:

  ```json
  {"schema_version": 1, "id": "358e39ea15c74ef092b588339c7b472d", "key": "P-13",
   "outcome": "error", "at": "2026-12-26T08:00:00Z", "text": "The window stayed closed.",
   "asked_by": "lead-a"}
  ```

  `confirm` omits `asked_by`. The writer must record the ID idempotently, exit `0` only after
  durable writes, close on `confirm`, or drop waiting/trial tags and hand to `asked_by` (or
  `answer_fallback`) on `error`. Repeat the same outcome/text after failure to reuse the ID.
- On `--error`, `poll --apply` retries deferred Callboard DMs. State is in `waiting-answers.json`.
  Finish pending writes and remove `confirm_tag`, `asked_by_field`, `detail_field`, `answer_command`
  and `answer_fallback` before rolling back.

  Five separate replies (confirm, error with message pending, error with no recipient, refused
  repeat, failed writer):

  ```jsonl
  {"event": "waiting-answer", "status": "answered", "key": "P-1", "id": "1678773bdd49422ca21a0ec623b5ccfe", "outcome": "confirm", "at": 1798436039}
  {"event": "waiting-answer", "status": "answered", "key": "P-4", "id": "7ad116f39b7d45139697847121105c0a", "outcome": "error", "notification": "pending", "at": 1798436042}
  {"event": "waiting-answer", "status": "answered", "key": "P-5", "id": "6b3e415cc6134c6aace0b5b34c7ee2c2", "outcome": "error", "notification": "no-recipient", "at": 1798436042}
  {"event": "waiting-answer", "status": "refused", "key": "P-3", "reason": "unknown-key", "at": 1798436042}
  {"event": "waiting-answer", "status": "error", "key": "P-3", "error": "answer-command-failed", "id": "25b77fb65d1f48b3a76f6b5c7e718c83", "at": 1798436041}
  ```

### Waiting tasks (`tasks.toml`) in full

All five keys are required (`48 KiB` file cap, no extras): `list_command`, `area_field`,
`recipients`, `triage_recipient`, `allowed_tags`.

- Every recipient (including triage) must be on the recipient list and clock policy.
- Keys must match `[A-Z][A-Z0-9]{0,15}-[0-9]{1,10}` (invalid keys count under
  `Tasks that could not be named: N`); tags must match `[a-z][a-z0-9_-]{0,23}`.
- Runs at most once every 10 minutes after GitHub/update/idle rounds (5 s timeout, 1 MiB stdout,
  closed stdin, stderr discarded, `PATH`/`HOME`/`LANG` only).
- Batches up to 15 tasks per recipient (60 KiB message budget). Retries up to 3 failures before
  logging `gave-up` (`delivery attempts exhausted`).
- Ledger: `poll-tasks.json` (16 MiB cap; stores UID digests only, never titles/bodies/areas).
  Forgets settled UIDs that leave the list; moving an area to a new recipient re-announces once.
- To move into `rules/tasks.toml`, verify all recipients are in `recipients.toml` and clock policy,
  commit byte-for-byte, and run `slimemold sync --rules-commit FULL_COMMIT_ID` at your terminal.

### Ready tasks (`ready-tasks.toml`) in full

Required keys: `list_command`, `owner_field`, `absent_minutes` (integer >= 1). Optional `[pace]`:

```toml
[pace]
priority_field = "priority"
slow = ["high", "max"]
stop = ["max"]
```

- When `[pace]` is present, absent-owner wakes check the owner's rendered subscription in
  `provider-out.engines.json` against `pace.json` (optional `ok` list; empty `slow`/`stop` holds all
  priorities; `priority_field` reads a top-level key on each task row, default `"priority"`, not
  under `fields`). Unmanaged providers and stale/missing readings without pins are allowed. Paced
  tasks wait without consuming their notice or resetting the absence timer.
- For owners that hand their tasks to spores, `[pace]` can ask for room on any subscription instead
  of the owner's own. Use `dispatch_high` in place of `slow`, `stop` and `ok`:

  ```toml
  [pace]
  dispatch_high = ["high", "max"]
  ```

  An absent owner is then woken only while `slimemold dispatch` would find a subscription for the
  task, by the same check: pins, outages, reserves, surplus and `[use_up]` included. The list names
  the task priorities you dispatch with `--priority high`; all others count as `normal`, and `[]`
  makes every task `normal`. It needs `pace.toml` and `spores/levels.toml`, and counts the
  subscriptions that appear in both, at any level. A provider without figures in `pace.toml` does
  not count, because it would always have room; if no subscription appears in both, nothing is
  held. Project rules and the level a task needs are not known here, so a dispatch can still be
  refused. Missing or stale readings allow the wake.
- `dispatch_high` holds every listed task of an absent owner, also one that no spore can do, such as
  a release or a decision of the owner. Leave such tasks off this list, or give them a priority
  named in `dispatch_high`, which waits only while every subscription is out, full or reserved.
  Without `[pace]`, owners are woken whatever the room.
- With `dispatch_high`, an owner is woken again each time room comes back after it was gone, as long
  as the task is still listed and the owner has been absent for `absent_minutes`. While room stays,
  nothing is repeated. A reading that goes stale after there was no room counts as room here too,
  because `dispatch` would accept the task then. Take a started task off the list. A preview shows
  each held task of an absent owner as a line with `"status": "held"` and the `reason` that
  `dispatch` would give, with the time of the next try.
- Task JSON accepts optional `depends_on` and `waits`: non-empty `waits` keeps a task waiting;
  non-empty `depends_on` with empty/omitted `waits` marks a linked task free.
- Absent owners are woken by Callboard DM after `absent_minutes` of verified absence (resets on any
  running/starting/uncertain session).
- Confirmed running owners (matched Bellhop + local HooklineSinker session/process) receive one
  `bellhop send --session-only` notice per linked task that newly becomes free. First read with no
  `poll-ready-tasks-free.json` baselines already-free linked tasks without replaying them.
- Batches up to 15 keys, 3 failure retries; a failed command or invalid list logs `ready-task-error`
  and forgets no tasks. Ledgers: `poll-ready-tasks.json` and
  `poll-ready-tasks-free.json` under `ready-tasks.lock` (8 MiB cap each). Remove `[pace]` before
  rolling back to a build without ready-task pacing, and `dispatch_high` before rolling back to one
  without that key. The ledgers keep their format.

### Stalled tasks (`stalled-tasks.toml`) in full

One required key: `quiet_hours` (integer >= 1). Reads `work.toml` beside the account's sync config
even if `poll --config` points elsewhere.

- Matches tasks in `in_progress_states` with a valid unique key per owner, belonging to a
  sync-config agent, whose `updated` and owner idle (or absent) time are both >= `quiet_hours`.
- A live spore holds its owner's message unless its own pinned native session is idle
  for `quiet_hours` too.
- Rechecks task and session evidence before each send; up to 15 keys per Callboard DM, 3 retries.
- Only a new `updated` (microsecond precision) or new owner re-arms a notice.
- Ledger: `poll-stalled-tasks.json` under `stalled-tasks.lock` (8 MiB cap; no titles stored).
- Removing the rule turns it off and leaves the ledger in place. See
  [Updating and rolling back](updating-and-rolling-back.md#4-before-going-back-over-several-versions)
  for downgrade steps.

## Where to go next

- [GitHub poll](github-poll.md): set up `poll.toml`, tokens, reminders and quiet pull requests.
- [Schedules and the clock](schedules-and-the-clock.md): install `recipients.toml` and run the
  clock service.
- [Spores and levels](spores-and-levels.md): hand work to spores and track their progress.
- [Sandboxes and private projects](sandboxes-and-private-projects.md): limit what a spore can touch.
- [Usage and limits](usage-and-limits.md): subscription pacing figures used by `[pace]` and `work --json`.
- [Alerts and the daily digest](alerts-and-the-daily-digest.md): alerts and daily digest summaries.
- [Health, history and the watchdog](health-history-and-the-watchdog.md): read logs and run history.
- [All guides](README.md): the complete list of user guides.
- [Commands](commands.md#work), [Commands](commands.md#waiting) and
  [Configuration files](configuration-files.md#worktoml): complete lookup entries.
