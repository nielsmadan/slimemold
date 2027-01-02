# JSON output

> [!WARNING]
> Slime Mold is pre-alpha. Commands, files and formats change without notice.

This page is for programs that read JSON printed by `slimemold`. For options, text output and exit
codes, see [Commands](commands.md). Two versioned contracts live in their own documents:

- [Health contract](../health-contract.md): `health --json`, `selfcheck --json`, `policy
  start-check --json` and the pause marker.
- [Daily token-usage report schema](../usage-report-schema.md): `usage report --json`.

Every timestamp below is Unix seconds unless a field says UTC RFC 3339 (`...Z`). Absent values are
`null` unless marked optional or omitted.

## `cleanup`

`cleanup run` writes one private JSON file to `<state_dir>/cleanup/runs/` (kept for 90 days) and
records `cleanup-run` in run history. `cleanup run --json` prints the same object with `event` and
`status` added; a run that did not execute prints only `event` and `status` (plus `error` on
failure).

| Field | Type | Null / omitted | Meaning |
| --- | --- | --- | --- |
| `schema_version` | integer | never | `1` |
| `mode` | string | never | `"apply"` or `"dry_run"` |
| `started_at` | integer | never | Start time in Unix seconds |
| `finished_at` | integer | `null` if cut off | End time in Unix seconds |
| `disk_before` | object | never | Size and free space of each involved filesystem |
| `disk_after` | object | `null` if cut off | Size and free space after the run |
| `deleted` | array | never | Objects with `path`, `kind`, `allocated_bytes`, `reason`; worktrees add `repo`, `branch`, `pr_number`, `head_sha` (in `dry_run`: what would be deleted) |
| `total_deleted_bytes` | integer | never | Sum of `allocated_bytes` in `deleted` |
| `kept` | array | never | Largest first: `path`, `kind`, `allocated_bytes` (`integer \| null`), `reason`, optional `idle_hours`, optional `detail` |
| `absent_targets` | array | never | Configured exact targets that were already gone |
| `errors` | array | never | Error strings from the run |

`allocated_bytes` counts occupied blocks, not guaranteed reclaimed space when blocks are shared;
compare `disk_before` and `disk_after`.

`cleanup report --json` reads finished and unfinished run files and changes nothing. Top-level
fields: `schema_version` (`1`), `generated_at`, `days` (default `14`, max `90`), `runs` (`count`,
`applied`, `unfinished`, `with_errors`), `deleted` (`count`, `allocated_bytes`, `by_kind` mapping
each kind to `{"count", "allocated_bytes"}`), `growing` (kept folders larger than at the start of
the window, with `path`, `reason`, `first_bytes`, `latest_bytes`, `growth_bytes`), `latest` (latest
run object or `null`), and `problems`.

See [Housekeeping](housekeeping.md#cleanup-in-full) for cleanup policy rules.

## `cycle`

### `cycle status --json`

| Field | Type | Null / omitted | Meaning |
| --- | --- | --- | --- |
| `schema_version` | integer | never | `1` |
| `paused` | boolean | `null` if unreadable | Whether starts are paused |
| `sessions` | array | never | Bound, non-ended managed agents: `{"agent", "harness", "session_id"}` (`session_id` may be `null`) |
| `ended_sessions` | array | never | Bindings whose recorded process has exited (`agent`, `harness`, `session_id`) |
| `unmanaged_sessions` | array | never | Verified unmanaged sessions (`agent`, `harness`, `session_id`) |
| `leftovers` | object | never | `status` (`"ok"`, `"partial"`, `"unavailable"`), `issues` (list of codes, e.g. `unmatched_live_binding`), `findings` (integer count) |
| `worktrees` | array | never | Worktrees with work on no remote: `path`, `branch` (`string \| null`), `changed` (count), `unpushed` (count) |
| `problems` | array | never | Strings naming what could not be read |
| `unchecked` | array | never | Fixed list of things `cycle status` does not inspect |
| `open` | array | never | Human-readable summary lines keeping the fleet open (`[]` when clean and paused) |

### `cycle-request`, `cycle-start`, `cycle-forced` events and `cycle.forced.json`

- **`cycle-request`** (logged on each applied service tick while a pause marker asks for shutdown):
  `request` (marker `id`, when readable) and `status`:
  - `ended`: `cycle` (ID in `cycle.json`), `sessions` (count recorded; `0` if none bound).
  - `unfinished`: same plus `not_ended` (each `{"agent", "session", "asked", "process"}` where
    `process` is `"running"` or `"unverified"`), `problems`, `reason`.
  - `busy-lock`: another `cycle` command holds the lock.
  - `refused`: nobody may be asked (`reason`).
  - `ignored`: invalid, expired, future, unreadable or unsafe marker (`reason`).
  - `error`: failure asking (`error`, printed on stderr).
  - Optional `start`: `"not noted: <reason>"` when `cycle.requested.json` could not be written.
- **`cycle-start`** (logged while serving an automatic start after a requested shutdown, under
  `clock-tick` for the initial pass and `clock-cycle-start` when the supervised `cycle-start` lane
  emits a follow-up event): `status` (`"requested"`, `"back"`, `"overdue"`, `"refused"`, `"failed"`,
  `"ignored"`, `"busy-lock"`), `cycle` (shutdown ID when available), `reason` (begins with
  `"its note stays"` if the note could not be removed), and optional `exited` (sorted list of agent
  names that reached a verified live binding in this round and have since exited with an unknown
  exit reason; omitted when empty). Failed room-alert delivery emits `cycle-start-report` on
  stderr. Observed live bindings during the round are kept in the private sidecar
  `cycle.requested.seen.json` (`version`, `cycle`, `asked_at`, `returned`), leaving
  `cycle.requested.json` at version 1 with unchanged keys.
- **`cycle-forced`** (one history row per forced pane close): `cycle`, `agent`, `session`,
  `harness`, `rung` (`"confirmed"` or `"unseen"`), `shown_for` (seconds the notice was seen or
  `null`), `began`, `status` (`"ended"`, `"still running"`, `"not observed"`), `closed` (boolean),
  `unsaved` (fleet worktree lines), `unread_places` (integer count). Alert key:
  `slimemold-forced-<shutdown>-<session>-<history row>`.
- **`cycle.forced.json`** (state file, max 1 MiB; previous shutdown rotated to
  `cycle.forced.previous.json`): top-level `version` (`1`), `id` (shutdown ID), and `runs` (each
  run: `at`, `unseen`, `unsaved`, `unread`, `entries`). Each entry holds `agent`, `session_id`,
  `harness`, `pid`, `process_started_at`, `at`, `shown_for`, `outcome` (`"ending"`, `"ended"`,
  `"ended by itself"`, `"left alone"`, `"still running"`, `"not observed"`), `detail`, `socket`,
  `pane`, `members`, and `closed`.

See [Pausing and stopping](pausing-and-stopping.md).

## `fork start`

Always prints one JSON object (no `--json` flag):

- Success: `version` (`1`), `status` (`"started"` or `"already_running"`), `operation_id`,
  `session_id`, `tmux_socket`, `tmux_session`, `tmux_pane`.
- Refusal: `{"version": 1, "status": "refused", "error": {"code", "message"}}`. Codes:
  `invalid_request` (exit `2`), `paused` (`75`), `start_unavailable` (`69`), retryable exit `1`
  (`invalid_receipt`, `launcher_unusable`, `tmux_unavailable`, `state_unusable`, `busy`), terminal
  exit `1` (`start_failed`, `fork_gone`, `receipt_changed`, `other_server`, `unsure`).

See [Day-to-day operation](day-to-day-operation.md#4-talk-to-a-copy-while-the-original-works-on).

## `models --json`

Returns `schema_version` (`1`), `generated_at`, `status` (`"off"`, `"unread"`, `"ok"`), `problem`,
`source` (`{"name", "url"}`), `fetched_at`, `index_version`, and `profiles` (one row per
profile/level assignment: `profile`, `level`, `provider`, `model`, `effort`, `score`,
`cost_per_task_usd`, `beaten_by`, which is `null` when unassigned, unmatched, or unbeaten). See
[Spores and levels](spores-and-levels.md#model-benchmarks-models-and-models-refresh).

## `pace --json`

Returns `schema_version` (`1`), `generated_at`, and `subscriptions` (each object has
`subscription`, `level`, `known`, `used`, `room`, `resets_at`, `fetched_at`, `full_until`,
`pinned_until`, `reserve_until`, `window`, and booleans `surplus` and `use_up`). See [Usage and limits](usage-and-limits.md).

## `pulls --json`

Reads `<state_dir>/pulls.json` (no GitHub calls; exit `1` if poll is off, missing, unreadable, or
`dev` changed).

Top-level fields: `schema_version` (`1`), `generated_at`, `maintainer`, `warnings` (strings naming
why `stale`/`parked` could not be determined), and `repos` (every repository in `poll.toml`).

Each `repos[]` object has `repo`, `read_at` (`null` if never read), `complete` (boolean; `false` on
failed/timed-out/cut reads), `history_since` (Unix second back to which closed/merged rows are whole,
up to 14 days, or `null`), and `pulls` (newest number first).

Each `pulls[]` object has:

| Field | Type | Null / omitted | Meaning |
| --- | --- | --- | --- |
| `number`, `url`, `title` | integer, string, string | never | PR identity; control characters replaced with spaces |
| `state` | string | never | `"draft"`, `"open"`, `"closed"`, or `"merged"` |
| `agent` | string | `null` if unknown | Lead, claim, or last known open-state agent |
| `head` | string | `null` if absent / unknown | Head commit SHA |
| `checks` | string | never | `"passing"`, `"failing"`, `"running"`, `"none"`, or `"unknown"` (`"none"` for closed/merged) |
| `conflict` | boolean | `null` if undecided / closed / merged | Whether GitHub reports a conflict |
| `created_at`, `updated_at` | integer | never | Unix seconds |
| `closed_at`, `closed_by`, `closing_comment` | integer, string, string | `null` unless closed | Last comment cut to 300 chars; `closed_by` checked in last 5 close/comment events |
| `merged_at`, `merged_by` | integer, string | `null` unless merged | Merge time and actor |
| `answers` | object | never | `{"maintainer": bool \| null, "look_closer": bool \| null}` (both `null` without `reviewed-merges.toml` or unreadable block) |
| `maintainer_text`, `look_closer_text` | string | `null` as above | Line text from `Yes`/`No`, cut to 200 chars |
| `waiting_for` | object | never | `{"kind", "who"}` (table in [GitHub poll](github-poll.md#pull-request-list)) |
| `stale` | boolean | omitted on closed/merged; `null` if unknown | Whether PR is stale |
| `parked` | object | omitted on closed/merged; `null` if unparked | `{"reason", "at", "by"}` |

See [GitHub poll](github-poll.md#pull-request-list).

## `resources`

- **`resources disk --json`**: `schema_version` (`1`), `path`, `at`, `total_bytes`, `free_bytes`,
  `available_bytes`, `available_source` (`"macos_important"` or `"statvfs"`), `available_known`
  (boolean; when `false`, `available_bytes` equals `free_bytes`), `valid` (boolean), `severity`
  (`"critical"`, `"warning"`, or `null`), `reason` (`"free_floor"`, `"available_low"`,
  `"disk_unavailable"`, `"disk_policy_unavailable"`, or `null`), `max_builds_to_start`,
  `max_builds_to_keep_running`, and `thresholds` (`null` if unconfigured):

  | `thresholds` field | Type | Null / omitted | Meaning |
  | --- | --- | --- | --- |
  | `available_warning_bytes` | integer | `null` if unset | Warning limit for available space in bytes |
  | `free_floor_bytes` | integer | `null` if unset | Critical floor for immediately writable free space in bytes |
  | `window_seconds` | integer | never | Sustained window before warning fires (default `300`) |
  | `build_tiers` | array | `null` if unset | Ordered tiers; each entry has `start_free_bytes`, `stop_free_bytes`, `start_available_bytes`, `stop_available_bytes` |

- **`resources status --json`**: top-level fields `schema_version` (`1`), `latest` (reading object
  below, or `null` before first sample), `findings` (up to 256 active findings),
  `active_finding_count` (total integer count), and `recent_findings` (up to 20 recently closed
  findings).

  `latest` reading fields:

  | Field | Type | Null / omitted | Meaning |
  | --- | --- | --- | --- |
  | `boot` | string | never | Boot UUID |
  | `at` | integer | never | Sample time in Unix seconds |
  | `elapsed` | number | never | Monotonic elapsed seconds |
  | `awake` | number | `null` if unavailable | Awake seconds since boot |
  | `pressure` | string | never | Memory pressure (`"normal"`, `"warning"`, `"critical"`, `"unknown"`) |
  | `counters` | object | never | Map of counter name (e.g. `process_slots`, `file_entries`) to `{"observed": int, "ceiling": int}` |
  | `issues` | array | never | Coverage and probe issue codes (e.g. `memory_processes_unavailable`, `disk_unavailable`) |
  | `ownership_issues` | array | never | Ownership lookup issue codes |
  | `compressed_bytes`, `swap_used_bytes` | integer | `null` if unavailable | System compressed memory and swap usage in bytes |
  | `process_count` | integer | never | Total processes observed in this reading |
  | `process_inventory_complete` | boolean | never | `false` when `process_inventory_partial` or `process_inventory_unavailable` is in `issues` |
  | `complete_uid` | integer | `null` if not UID-scoped | UID whose inventory was complete |
  | `continuity` | string | never | `"first"`, `"continuous"`, `"gap"`, `"sleep"`, or `"boot_change"` |
  | `processes` | array | never | Up to 8 largest processes by RSS: `pid`, `parent`, `started_us`, `uid`, `name`, `cpu_ns`, `rss_bytes`, `current_owner`, `historical_owner` (each owner `{"agent", "session", "launch", "verified_at"}` or `null`) |
  | `memory_processes` | array | omitted when empty (outside macOS `warning`/`critical`, or when `top` fails/times out) | Up to 10 largest processes by footprint: `pid`, `name`, `footprint_bytes`, `compressed_bytes` (`int \| null`) |
  | `disk` | object | omitted if unread | Same disk reading fields as `resources disk --json`, without `schema_version`, `at`, or `valid` (and omitting `severity`, `reason`, `max_builds_to_start`, `max_builds_to_keep_running`, and `thresholds` when `[disk]` is unconfigured) |

  `findings[]` and `recent_findings[]` entries:

  | Field | Type | Null / omitted | Meaning |
  | --- | --- | --- | --- |
  | `id`, `kind`, `boot` | string | never | Finding ID, kind (`"process_cpu"`, `"session_cpu"`, `"memory_pressure"`, `"counter"`, `"disk"`), and boot UUID |
  | `at`, `started_at` | integer | never | Latest and opening sample times (Unix seconds) |
  | `elapsed`, `started_elapsed`, `duration_seconds` | number | never | Monotonic elapsed times and sustained duration |
  | `awake` | number | `null` if unavailable | Awake seconds |
  | `status` | string | never | `"pending"`, `"active"`, `"resolved"`, or `"unknown"` |
  | `min_usage`, `max_usage` | number | `null` if inapplicable | Observed range while open |
  | `recovering` | boolean | never | Whether the finding is recovering toward resolution |
  | `owner_end_verified`, `process_exit_verified` | boolean | never | Always `false` in stored findings |

  Additional kind-specific detail keys (such as `process`, `worker_count`, `usage`,
  `usage_is_lower_bound`, `pressure`, `severity`, `reason`, `critical_since`, and `breach` —
  `{"severity", "reason"}` keeping the last crossed limit on `kind: "disk"` findings) are flattened
  onto the finding object.

- **`resources history --json`**: `schema_version` (`1`) and `readings` (array of objects with the
  same schema as `latest` above; passing `--pid` filters each reading's `processes` array to that
  PID).
- **`resources adopt --json` / `defer --json` / `follow --json`**: return the case summary (or
  `id`, `status`, `reason`, optional `next_check_at`, `adoption`); on `case_busy`, retry at the
  returned time.
- **`resources inspect --boot UUID --pid PID --started-us USEC --json`**: descriptors, sockets, and
  per-process descriptor limit.
- **`resources register-exclusive --boot BOOT --pid PID --started-us USEC --json`**: records an
  exclusive workload with evidence prefix `run:<member nonce>` or `dispatch:<attempt ID or receipt>`.

See [Housekeeping](housekeeping.md#machine-resources-and-disk-space-in-full).

## `sessions`

### `sessions --json`

Top-level: `schema_version` (`1`), `sessions` (array), `problems` (array of strings; non-empty
does not fail exit code `0`). Each `sessions[]` object:

| Field | Type | Null / omitted | Meaning |
| --- | --- | --- | --- |
| `name` | string | never | Agent name, verified `project/task` (spore), Callboard handle, tmux name, or conversation ID |
| `harness` | string | never | Agent program name |
| `state` | string | never | Hooklinesinker phase, `"not running"`, or `"unknown"` |
| `attachable` | boolean | `null` if tmux could not verify | Whether Bellhop's recorded pane and process still match |
| `session_id` | string | `null` if not running / unknown | Native session ID |
| `tmux` | object | `null` if none / unverified | `{"socket", "session", "pane"}` |
| `observed_at` | string | `null` if unknown | Reporter timestamp |
| `title` | string | `null` if absent | Conversation title |
| `model`, `tool`, `problem` | string | `null` if absent | Model, active tool, or last failed turn problem |
| `context_percent` | integer | `null` if absent | Context window usage percentage |
| `managed` | boolean | never | `true` only for configured permanent agent rows |
| `task` | string | `null` unless spore | Verified `project/task` for a spore |
| `side_of` | string | `null` unless side session | Owning configured agent name |
| `fork_of` | string | `null` unless fork | Owning configured agent name |

(`kind` appears in the plain-text table only, derived from `task`, `side_of`, `fork_of`, `managed`.)

### `sessions --recorded --json`

Top-level: `schema_version` (`1`), `sessions` (array), `problems` (array). Each `sessions[]` row:

| Field | Type | Null / omitted | Meaning |
| --- | --- | --- | --- |
| `harness` | string | never | `"claude"`, `"codex"`, `"pi"`, `"antigravity"`, or `"opencode"` (spores only) |
| `session_id` | string | never | Native session ID stored by Slime Mold. For an OpenCode spore, this is `ses_<attempt>` once startup reaches `ready`. |
| `home` | string | `null` if unrecorded | Harness home variable value at launch (do not assume default home) |
| `agent` | string | `null` for spores | Owning agent name for permanent agents, side sessions, and forks |
| `spore` | object | `null` unless spore | `{"attempt", "project", "task", "outcome"}`; `outcome` is `"accepted"`, `"dropped"`, or `"open"` (including retired without accept/drop) |
| `kind` | string | never | `"agent"`, `"spore"`, `"side"`, or `"fork"` |
| `running` | boolean | `null` if uncertain | `true` if recorded process or Hooklinesinker shows it alive; `false` only when both read clean and neither does |
| `ended_at` | string | `null` unless ended and `running == false` | UTC RFC 3339 recorded exit time (or observation time for permanent Antigravity, side, or fork sessions) |
| `resume` | boolean | never | Always `false` (starts open a new session) |

> [!WARNING]
> `running: false` and `ended_at` do not prove that nobody has the session open. They say that no
> recorded process is alive and that Hooklinesinker does not report the session as running, and it
> can miss an open one. Before you delete a session, run the command again and check the session itself
> for recent activity.

See [Day-to-day operation](day-to-day-operation.md).

## `spore list --json`

Top-level: `schema_version` (`1`), `dispatches` (array ordered by insertion; missing store returns
`{"schema_version": 1, "dispatches": []}`). Brief text, challenges, tokens, and PIDs are omitted.

| Field | Type | Null / omitted | Meaning |
| --- | --- | --- | --- |
| `project`, `task`, `receipt` | string | never | Request identity |
| `attempt` | string | `null` if never started | Attempt ID |
| `session` | string | `null` until bound | Native session ID |
| `caller` | object | subfields `null` on old rows / Codex / Antigravity effort | `{"agent", "harness", "model", "effort"}` of the session that ran `dispatch` |
| `profile` | string | never | Profile named or chosen at dispatch |
| `level`, `subscription`, `priority`, `reason` | string / int | omitted when not dispatched by level | Choice recorded in `request_choices` |
| `worker` | object | `model`/`effort` `null` on old rows | `{"harness", "model", "effort"}` recorded at start |
| `dispatched_at`, `started_at`, `accepted_at`, `exited_at` | integer | `null` if unrecorded | Unix seconds from stored records |
| `outcome` | string | never | `"waiting"`, `"starting"`, `"ready"`, `"merged"`, `"diagnosed"`, `"dropped"`, `"failed"`, or `"retired"` (derived solely from `dispatch.sqlite3`, never live processes; job attempts use `job_runs` outcomes) |
| `pulls` | array | never | Claimed PRs as `{"repo", "number"}` ordered by repo and number |
| `kind`, `job`, `job_run` | string | omitted unless job attempt | `"job"`, job name, and run ID from `job_runs` |

See [Spores and levels](spores-and-levels.md#listing-dispatches-spore-list---json) for how each
`outcome` maps to the dispatch tables (`delivered=1`, `answered=1`, `failure IS NULL`,
`attempt_acceptances`, `attempt_origin_merges`, `attempt_origin_diagnoses`, `attempt_drops`,
`attempt_readiness.failure`, `attempt_origin_starts.failure`, `attempt_receipt_exchanges.failure`,
`attempt_start_engines`).

## `standards --json`

Returns `schema_version` (`1`), `generated_at`, `stale_after_days`, `checked_at` (`null` before
first check), `standards`, `projects`, `problems`, and `totals`.

- **`standards[]`**: `id`, `title`, `kinds` (list of strings), `description`, `judged` (boolean).
- **`projects[]`**: `name`, `repo`, `owner`, `kinds` (list of strings), `results` (one entry per
  standard in `standards` order), and `totals` (`differs`, `follows`, `exception`, `not_applicable`,
  `unchecked`, `old`, `problems`, where `problems = differs + unchecked + old`).
- **`projects[].results[]`**: `standard` (standard ID), `status` (`"follows"`, `"differs"`,
  `"exception"`, `"not_applicable"`, or `"unchecked"`), `checked_at` (Unix seconds or `null`),
  `detail` (string or `null`), `reason` (exception reason string or `null`), and `stale` (boolean;
  `true` when `status != "not_applicable"`, `checked_at` is set, and
  `generated_at - checked_at > stale_after_days * 86400`).
- **`totals`**: `null` when unconfigured, when the config or store cannot be read, or when no
  standards or projects are stored yet; otherwise
  `complete` (`true` when `problems` is empty), `differs`, `follows`, `exception`, `not_applicable`,
  `unchecked`, `old`, `problems`, `affected_projects` (projects with `differs > 0`), and
  `total_projects`. Totals cover every standard and project without filtering by kind; a client that
  filters by kind counts the filtered subset itself.

See [Housekeeping](housekeeping.md#project-standards-in-full).

## `start --json`

Returns one JSON object describing the outcome of `slimemold start` (`--wake` always prints JSON and
exits `0`).

| Field | Type | Null / omitted | Meaning |
| --- | --- | --- | --- |
| `schema_version` | integer | never | `1` |
| `outcome` | string | never | `"started"`, `"already_running"`, `"deferred"`, or `"failed"` |
| `request_id` | string | omitted unless `--wake` | Request ID echoed from Bellhop's wake input |
| `attempt_id` | string | `started`; optional on non-`--wake` `deferred` | Start attempt identifier |
| `deadline` | string | `started` only | UTC RFC 3339 startup deadline |
| `session_id` | string | `already_running`; non-`--wake` `started` with `--wait` | Bound session ID |
| `retry_at` | string | `deferred` only | UTC RFC 3339 retry time (capped at 15 minutes) |
| `reason` | string | `failed`, and non-`--wake` `deferred` | Fixed machine-readable reason code (e.g. `start_in_progress`, `sandboxed_queued`, `config_out_of_sync`) |
| `message` | string | `failed`, and non-`--wake` `deferred` | Short explanation |

If a `started` attempt passes its deadline before the reply is formatted (without `session_id`),
the output switches `outcome` to `"deferred"` with `retry_at` (and non-`--wake` adds `reason:
"start_in_progress"`, `message`, and `attempt_id` when present). Direct exit codes: `0`
(`started` / `already_running`), `75` (`deferred`), `1` (`failed`), `2` (usage error). See
[Agents](agents.md#managed-start).

## `waiting`

All `waiting` subcommands emit one JSONL object per event (with `event` set to `"waiting-refresh"`,
`"waiting-collect"`, `"waiting-serve"`, `"waiting-snooze"`, `"waiting-unsnooze"`, or
`"waiting-answer"`). Exact fields, refusal codes and sample replies are in
[Tasks and open work](tasks-and-open-work.md#rebuilding-and-snoozing-the-waiting-list) and
[Tasks and open work](tasks-and-open-work.md#answering-a-trial).

## `work --json`

Read-only snapshot for views (`schema_version`: `1`, `generated_at`, `stale_after_days`, `warnings`,
`subscriptions`, `sources`, `owners`, `unowned`, `projects`, `waiting_for_maintainer`, `providers`).

- **`sources`**: keys `tasks`, `pulls`, `workers`, `sessions`; each `{"status", "read_at"}` where
  `status` is `"ok"`, `"unconfigured"` (`tasks` only), or `"unreadable"`, and `read_at` is `null`
  unless `"ok"`. When a source is not `"ok"`, its lists are `[]` and counts are `null` (never `0`).
- **`owners[]`**: every configured agent (by name) followed by `extra_owners` in file order:
  - `name`, `group` (subdirectory under `agents_dir`, or `null`), `kind` (`"managed"` or `"extra"`).
  - `session`: `{"state", "since", "title"}` or `null` if unavailable (`state` uses `sessions`
    words: `working`, `idle`, `compacting`, `permission`, `not running`, `unknown`).
  - `counts`: `{"in_progress", "blocked", "for_maintainer", "pulls", "workers", "stale"}`.
    `for_maintainer` counts tagged tasks plus PRs with `waiting_for.kind == "maintainer"`.
  - `tasks[]`: `key`, `title` (cut to 140 chars), `state` (tracker word), `phase` (`"in_progress"`,
    `"blocked"`, `"other"`, `"unknown"`), `hold_reason` (cut to 1,000 chars or `null`), `link`
    (raw, uncut, or `null` if > 500 chars / whitespace / unprintable), `updated_at`,
    `for_maintainer`, `stale` (`null` if no threshold or `updated_at`; blocked with `hold_reason` is
    never stale), `step` (integer or `null`), `waits_for` (up to 20 `{key, title, state}`, `[]` for
    none, `null` if unreported), `project` (`null` if absent), `pull_state` (matching PR `state` from
    `pulls.json`, or `null`).
  - `pulls[]`: that owner's `"open"` and `"draft"` rows from [`pulls --json`](#pulls---json), each
    with `repo`.
  - `workers[]`: live/closing spores (`project`, `task`, `profile`, `state`:
    `"starting"` / `"running"` / `"closing"`, `since`).
- **`unowned`**: `{"count", "counts", "tasks"}` (at most 50 tasks; maintainer first, then blocked;
  `counts.pulls` and `counts.workers` are `null`).
- **`projects[]`**: `[projects]` entries from `work.toml` as `{"name", "owner", "repos", "waiting_count", "waiting_complete", "counts"}`
  (`repos` is `null` if `poll.toml` cannot be read). `waiting_count` counts entries in
  `waiting_for_maintainer.items` whose `group` is not `"on_hold"` and that match `repos` (for
  `kind: "pull"`) or the project's task keys (for `"task"` / `"wait"`). `waiting_complete` is
  `true` only when `waiting_for_maintainer.complete` is `true`, `sources.tasks.status == "ok"`, and
  `repos` is not `null`. `counts` holds `{"in_progress", "blocked", "not_started", "by_state"}`
  (`by_state` is `[{"state", "count"}]` sorted by count descending, state ascending, `null` last);
  all four fields are `null` when `sources.tasks.status != "ok"`.
- **`providers`**: `{"status", "out", "moved", "waiting", "nightly"}` (`out[]` has `provider`,
  `until`, `since`, `by`; `status` is `"ok"` or `"unreadable"` with `null` outage fields). When
  present, `nightly` holds `night` (date string), `decided` (boolean), `unfinished` (boolean), and
  `places.<agent>` (`home`, `provider`, `since`, `room_after_next_day`, `back`).
- **`waiting_for_maintainer`**: `{"complete", "problems", "items", "snoozed", "counts", "waiting_count"}`.
  Each entry in `items[]` carries `group` (`"pull"`, `"decision"`, `"action"`, `"confirm"`, or
  `"on_hold"`). `kind: "pull"` is always `"pull"`; otherwise `needs: "parked"` is `"on_hold"`,
  `"confirm"` is `"confirm"`, `"decision"` is `"decision"`, `kind: "task"` with `needs: null` whose
  matching tasks are all `blocked` is `"on_hold"`, and the rest are `"action"`. `counts` has one
  integer per group and `waiting_count` is `len(items) - counts.on_hold`. If `sources.tasks` is not
  `"ok"` and any `kind: "task"` item has `needs: null`, `complete` is `false` (and `problems` notes
  it) because the blocked-task fallback could not be verified. On
  `needs: "confirm"` items, optional `asked_by` names the requesting agent and `detail` gives trial
  instructions (collapsed plain text, max 1,000 chars). Optional `pushes[]` appears on individual
  `kind: "task"` entries inside `items` and `snoozed` (`repository`, `branch`, `commit`, `command`,
  `subjects`, `files`, optional `cut`; `waiting.json` on disk stores `pushes` at top level). Exact
  item kinds, `needs`, `bot`, `pull_state`, `pushes` and snooze fields are in
  [Tasks and open work](tasks-and-open-work.md#what-waits-for-the-maintainer),
  [Tasks and open work](tasks-and-open-work.md#pushes) and
  [Tasks and open work](tasks-and-open-work.md#answering-a-trial).
- **`subscriptions`**: same weekly figures and levels as [`pace --json`](#pace---json), or `null`.

See [Tasks and open work](tasks-and-open-work.md).
