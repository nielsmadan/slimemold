# Daily token-usage report schema

`slimemold usage report --json` prints one saved, sanitized daily token-usage report as versioned JSON. Another project can build its view strictly from this document without reading harness stores, running Ringleader, or importing Slime Mold.

Reading never starts a scan, never invokes `rl`, never acquires a write lock, and never writes state. A missing, stale, paused, unconfigured, or unreadable report is always an explicit visible state, never zeros.

## Command contract

| Command | Exit codes | Standard output |
|---|---|---|
| `slimemold usage report --json [--as-clock \| --config PATH --state-dir PATH]` | `0` for every visible report state; `1` on invalid argument combinations (for example combining `--as-clock` with `--config` or `--state-dir`) | One JSON object on stdout when exiting `0`; one line on stderr when exiting `1` |

## Versioning and compatibility

- Top-level `schema_version` is an integer major version. This document specifies version `1`.
- Consumers should ignore unknown fields and refuse an unknown `schema_version`.
- Adding a field is compatible within version `1`; removing, renaming, or retyping a field raises `schema_version`.
- Timestamps (`generated_at`) are integer Unix seconds in UTC, or `null` when no saved report is being presented.
- Calendar dates (`days[]`, `rows[].day`, `coverage[].day`) are ISO `YYYY-MM-DD` dates in the configured IANA `zone`.

## Envelope

```json
{
  "schema_version": 1,
  "status": "ok",
  "generated_at": 1774846800,
  "zone": "Europe/Berlin",
  "days": ["2026-03-29"],
  "warnings": [],
  "rows": [
    {
      "day": "2026-03-29",
      "agent": "sample-lead",
      "group": "spore",
      "project": "sample-project",
      "harness": "codex",
      "model": "gpt-6.3-astra",
      "input": 800,
      "output": 110,
      "cache_read": 200,
      "cache_write": 0,
      "cost": 0.012,
      "cost_partial": false
    }
  ],
  "coverage": [
    {
      "day": "2026-03-29",
      "harness": "codex",
      "complete": true,
      "reason": null,
      "excluded_sessions": 0
    }
  ]
}
```

| Field | Type | Meaning |
|---|---|---|
| `schema_version` | integer | Always `1` for this contract. |
| `status` | string | One of `ok`, `stale`, `missing`, `paused`, `unconfigured`, `unreadable`. |
| `generated_at` | integer or `null` | UTC Unix timestamp of the last saved refresh, or `null` for `missing`, `paused`, `unconfigured`, and `unreadable`. |
| `zone` | string or `null` | Configured IANA time zone name (for example `Europe/Berlin` or `UTC`), or `null` when `unconfigured` or when `usage.toml` itself is unreadable. |
| `days` | array of strings | Closed `YYYY-MM-DD` calendar dates retained in this report, sorted ascending, at most 30 days. Empty (`[]`) when no saved days are shown. |
| `warnings` | array of strings | Distinct fixed-vocabulary warning codes describing caveats on the report. |
| `rows` | array of objects | Aggregated token counts grouped by `(day, agent, project, harness, model)`. Empty (`[]`) when no measured usage is present or when `status` hides/lacks data. |
| `coverage` | array of objects | One entry per `(day, harness)` for each day in `days` and each harness configured when that day was collected, sorted by `(day, harness)`. |

## Visible states

| `status` | `generated_at` | `days`, `rows`, `coverage` | `warnings` | Meaning |
|---|---|---|---|---|
| `ok` | integer | Retained days (covering yesterday in `zone`), rows, coverage | `[]`, or subset of `["coverage_partial", "attribution_incomplete", "prior_report_archived"]` | Saved report is valid and includes yesterday in `zone`. |
| `stale` | integer | Retained days within the trailing 30 closed days, rows, coverage | Includes `"snapshot_stale"` (plus any `"coverage_partial"`, `"attribution_incomplete"`, or `"prior_report_archived"`) | Saved report is valid, but yesterday in `zone` has not been refreshed yet. Existing retained history remains visible and explicitly stale. |
| `missing` | `null` | All `[]` | `["snapshot_missing"]` | Usage is configured and not paused, but no saved report exists (or all retained days aged past 30 days, or `zone` changed since the last save). |
| `paused` | `null` | All `[]` | `["snapshot_paused"]` | `paused = true` in `usage.toml`, or (under `--as-clock`) the installed service pause marker is active or unreadable, or the installed clock policy is unavailable. Any saved file on disk is left intact. |
| `unconfigured` | `null` | All `[]` | `["snapshot_unconfigured"]` | `usage.toml` does not exist. `zone` is `null`. |
| `unreadable` | `null` | All `[]` | `["snapshot_unreadable"]` | `usage.toml` or `usage-report.json` cannot be read or fails schema validation. |

## Rows

Each entry in `rows` represents one `(day, agent, project, harness, model)` bucket:

| Field | Type | Meaning |
|---|---|---|
| `day` | string | Closed ISO calendar date (`YYYY-MM-DD`) in `zone`, present in `days`. |
| `agent` | string or `null` | Attributed Slime Mold agent name, or `null` when unknown or ambiguous. |
| `group` | string or `null` | `"spore"` for a dispatched worker (`agent` and `project` are both non-null); for a permanent agent (`agent` is non-null, `project` is `null`), the label the installation set for that exact agent name in the `[agent_groups]` table of `usage.toml`, which applies whatever the agent's folder situation is, else the immediate parent folder name under the configured `agents_dir` where the agent is defined. `null` when `agent` is `null`, and for a permanent agent with no configured label when it is not in a subfolder, when its name is duplicated, when its folder name is reserved (`spore`) or invalid, or when the `agents_dir` configuration or the agent definition cannot be read or is ambiguous. An entry never changes `agent`, `project`, token counts, or the saved file: it only labels rows already attributed to that agent. Resolved when the report is printed and not stored in `usage-report.json`. |
| `project` | string or `null` | Attributed project name, or `null` when unknown, ambiguous, or not applicable. |
| `harness` | string | One of `antigravity`, `claude`, `codex`, `pi`. |
| `model` | string or `null` | Sanitized model identifier, or `null` when absent or rejected by identifier validation. |
| `input` | integer (`>= 0`) | Non-overlapping uncached input tokens. |
| `output` | integer (`>= 0`) | Non-overlapping output tokens (reasoning and image output subsets are not added again). |
| `cache_read` | integer (`>= 0`) | Non-overlapping cache-read input tokens. |
| `cache_write` | integer (`>= 0`) | Non-overlapping cache-write input tokens (5m/1h retention subsets are not added again). |
| `cost` | finite number (`>= 0`) or `null` | Aggregated list-price cost in USD from Ringleader's export, or `null` when no aggregated total had a price. Never `0` to mean unpriced. |
| `cost_partial` | boolean | `true` when `cost` is a floor because at least one aggregated total was partial or because priced and unpriced totals with tokens were mixed; `false` when all totals with tokens were priced or none were priced (`cost` is `null`). |

### Counting and non-overlap rules

Ringleader counts and deduplicates incremental usage on the target closed calendar day in `zone`. It returns non-overlapping input, output, cache-read and cache-write totals per session and model through `rl usage daily --totals`. Slime Mold attributes each total using the first matching session, root session or parent session record, then sums the totals into report rows.

### Attribution rules

Slime Mold looks up each row's native session ID, root session ID, and parent session ID in that order. Each lookup uses the row's harness and searches Slime Mold's launch, attached session, child run and dispatch records (`launches/`, `attached-sessions/`, `child-runs/` and `dispatch.sqlite3`). The first match determines attribution. Slime Mold never infers an agent or project from a working directory, repository path, or transcript folder.

- **Permanent agents** (recorded in `launches/`): attributed as `(agent = <agent name>, project = null)`. No project is inferred for a permanent agent. When printed, `group` is the `[agent_groups]` label configured for that exact agent name in `usage.toml`, which applies even when the agent has no subfolder, a duplicated name, a reserved or invalid folder name, or an unreadable definition; without a configured label it is the immediate parent folder name under the configured `agents_dir` containing `<agent name>/agent.toml`, and `null` in the cases above or when that configuration or folder cannot be read.
- **Dispatched workers (spores)** (recorded in `dispatch.sqlite3`, joined with `launches/`): attributed as `(agent = <dispatching lead>, project = <request project>)`, with `group = "spore"`. A spore handle (`spore-<32hex>`) is never emitted as an `agent` value.
- **Side sessions and forks** (recorded in `attached-sessions/`): attributed to the agent they were started from, or to the worker's lead and project. For `fork start` that is the name given with `--original`. A record without a native session ID is skipped.
- **One-shot runs through Pratfall** (recorded in `child-runs/`): attributed to the agent, or to the worker's lead and project, whose launch the log file is named after. Nothing inside the file can name another owner. Runs without a native session ID, or on a harness that usage reports do not cover, are skipped.
- **Sub-agents:** attributed to the first matching session, root session or parent session record, so they inherit the `agent`, `project` and `group` of the session that started them.
- **Unknown or conflicting sessions:** rows with no matching record, a matching record of a worker without a dispatch record, or conflicting claims at the first matching ID are attributed as `(agent = null, project = null)`.
- If reading `launches/`, `attached-sessions/`, `child-runs/` or `dispatch.sqlite3` encounters a damaged record, a record that names no usable owner, a file that is not a private regular file or a size limit during refresh, the refresh still saves token totals and sets the `attribution_incomplete` warning.

## Coverage

Each entry in `coverage` describes one `(day, harness)`:

| Field | Type | Meaning |
|---|---|---|
| `day` | string | Closed ISO calendar date (`YYYY-MM-DD`) in `zone`, present in `days`. |
| `harness` | string | One of `antigravity`, `claude`, `codex`, `pi`. |
| `complete` | boolean | `true` when Ringleader reports `day_complete: true` for the harness, the day has zero responses with missing usage figures, and the harness has zero reported `source_changed` or `source_unavailable` gaps. |
| `reason` | string or `null` | `null` when `complete` is `true`; otherwise one code from the fixed vocabulary below. |
| `excluded_sessions` | integer (`>= 0`) or `null` | Number of distinct sessions skipped for this harness by Ringleader's exclusion list, or `null` when an excluded folder could not be listed to count its sessions ("some"). |

The report's `complete` field reflects gaps and missing figures dated to the requested day. A positive `gaps.source_unavailable` or `gaps.source_changed` count in Ringleader's coverage makes the harness incomplete regardless of the gap's date or the value of `day_complete`. If both counts are positive, the report uses `source_unavailable`. For an export that omits `gaps`, coverage is derived from the existing day fields and reason.

When a refresh reports either source gap, any earlier read of the same harness and day without a source gap supplies both the rows and coverage. When both reads have a source gap, the report uses the latest coverage and keeps the earlier rows only if they measured more tokens across the four token columns. A read without a source gap replaces both the rows and coverage.

### Fixed `coverage[].reason` vocabulary

`coverage[].reason` distinguishes two classes of incomplete coverage:

- **Real gaps** (every code below except `missing_usage`): files, roots, records, or timestamps could not be read or attributed to the day in full. Real gaps always take precedence over `missing_usage`.
- **`missing_usage`** ("some answers have no figures"): the harness emitted one or more responses without native token counts (for example, Antigravity `PLANNER_RESPONSE` steps that omit usage fields), with no other gap. Measured numbers stay and are shown as totals with this note.

For other reading gaps, the report uses Ringleader's reason when it is in this vocabulary and uses `incomplete` for an unfamiliar reason. Ringleader selects a reason in this order:

1. `source_unavailable`
2. `invalid_root`
3. `unsafe_path`
4. `unsupported_harness`
5. `unsupported_format`
6. `excluded`
7. `mixed_or_unknown`
8. `conflicting_admission`
9. `source_changed`
10. `malformed_record`
11. `incomplete_record`
12. `missing_session_id`
13. `invalid_timestamp`
14. `invalid_usage`
15. `unallocated_facts`
16. `cumulative_only`
17. `incomplete`
18. `missing_usage`

### Fixed `warnings` vocabulary

- `coverage_partial`: at least one entry in `coverage` has `complete: false`.
- `attribution_incomplete`: Slime Mold's launch records, attached session records, child run logs or dispatch store had a read error during a refresh reflected in the retained report.
- `prior_report_archived`: an unreadable or unrecognized prior `usage-report.json` (for example, unexpected file permissions or a file written by a newer schema version) was moved aside to `usage-report.unreadable.json` before writing the new report. Cleared on the next clean refresh.
- `snapshot_stale`: yesterday in `zone` is not present in `days`.
- `snapshot_missing`: configured and unpaused, with no saved days in the 30-day window.
- `snapshot_paused`: paused in `usage.toml`, or (under `--as-clock`) the installed service pause marker is active or unreadable, or the installed clock policy is unavailable.
- `snapshot_unconfigured`: no `usage.toml` exists.
- `snapshot_unreadable`: `usage.toml` or `usage-report.json` could not be read or validated.

## Retention and sanitization

- Only closed calendar days (`day < today` in `zone`) are collected; each refresh processes one closed day and never backfills.
- The saved report retains at most the trailing 30 closed calendar days (`today - 30 days <= day < today` in `zone`). Older days are trimmed on both refresh and read.
- Changing `zone` in `usage.toml` drops prior retained days from the old time zone on the next refresh (and `usage report` reports `missing` until refreshed in the new zone), because day boundaries differ across zones.
- If `usage-report.json` exists during a refresh but is unreadable or fails schema validation (for example wrong mode or a newer `schema_version`), Slime Mold moves it aside to `usage-report.unreadable.json` instead of silently discarding it, writes the new report with `prior_report_archived` in `warnings`, and records `prior_report_archived: true` in the refresh event.
- No native session ID, attempt ID, filesystem path, transcript folder, `rl` stderr, or raw error text ever appears in the saved report, CLI output, or run history.
