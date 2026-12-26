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
      "project": "sample-project",
      "harness": "codex",
      "model": "gpt-6.3-astra",
      "input": 800,
      "output": 110,
      "cache_read": 200,
      "cache_write": 0,
      "cost": null,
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
| `project` | string or `null` | Attributed project name, or `null` when unknown, ambiguous, or not applicable. |
| `harness` | string | One of `antigravity`, `claude`, `codex`, `pi`. |
| `model` | string or `null` | Sanitized model identifier, or `null` when absent or rejected by identifier validation. |
| `input` | integer (`>= 0`) | Non-overlapping uncached input tokens. |
| `output` | integer (`>= 0`) | Non-overlapping output tokens (reasoning and image output subsets are not added again). |
| `cache_read` | integer (`>= 0`) | Non-overlapping cache-read input tokens. |
| `cache_write` | integer (`>= 0`) | Non-overlapping cache-write input tokens (5m/1h retention subsets are not added again). |
| `cost` | `null` | Always `null` — Slime Mold computes no prices. |
| `cost_partial` | boolean | Always `false` because no partial price floor is computed. |

### Counting and non-overlap rules

- Counts are derived strictly from incremental usage observations returned by `rl usage daily` whose event time falls on the target closed calendar day in `zone`.
- Cumulative observations (`observations`) and untimed or whole-session totals (`unallocated`) are never added to token counts.
- **Claude:** streaming blocks sharing a `message.id` within a file collapse to the final line's counts, and copies across files (for example resumes or forks) are counted once in sorted file order. `input`, `cache_read`, and `cache_write` are already disjoint.
- **Codex:** uses incremental `codex_last_token_usage` only; paired `codex_total_token_usage` snapshots are used strictly to deduplicate repeated rate-limit-family emissions and archived copies, never added. Because Codex includes cached input inside `input_tokens`, `input` is `input_tokens - cached_input_tokens`. Records where `cached_input_tokens > input_tokens` are skipped and mark `codex` incomplete (`invalid_usage`).
- **Pi and Antigravity:** incremental entries are deduplicated by `(session_id, native_field, native_event_id)` in sorted `(source, record_line)` order.

### Attribution rules

Attribution joins exact `(harness, native session ID)` strictly against Slime Mold's own records (`launches/` and `dispatch.sqlite3`). Slime Mold never infers an agent or project from a working directory, repository path, or transcript folder.

- **Permanent agents** (recorded in `launches/`): attributed as `(agent = <agent name>, project = null)`. No project is inferred for a permanent agent.
- **Dispatched workers (spores)** (recorded in `dispatch.sqlite3`, joined with `launches/`): attributed as `(agent = <dispatching lead>, project = <request project>)`. A spore handle (`spore-<32hex>`) is never emitted as an `agent` value.
- **Unknown or conflicting sessions:** sessions absent from Slime Mold's records, orphan spore launches without a dispatch request, or sessions with conflicting claims are attributed as `(agent = null, project = null)`.
- If reading `launches/` or `dispatch.sqlite3` encounters a damaged record during refresh, the refresh still saves token totals and sets the `attribution_incomplete` warning.

## Coverage

Each entry in `coverage` describes one `(day, harness)`:

| Field | Type | Meaning |
|---|---|---|
| `day` | string | Closed ISO calendar date (`YYYY-MM-DD`) in `zone`, present in `days`. |
| `harness` | string | One of `antigravity`, `claude`, `codex`, `pi`. |
| `complete` | boolean | `true` when all configured roots for that harness reported complete coverage with no diagnostics or local aggregation issues; `false` otherwise. |
| `reason` | string or `null` | `null` when `complete` is `true`; otherwise one code from the fixed vocabulary below. |
| `excluded_sessions` | integer (`>= 0`) or `null` | Number of distinct sessions skipped for this harness by Ringleader's exclusion list, or `null` when an excluded folder could not be listed to count its sessions ("some"). |

### Fixed `coverage[].reason` vocabulary

`coverage[].reason` distinguishes two classes of incomplete coverage:

- **Real gaps** (every code below except `missing_usage`): files, roots, records, or timestamps could not be read or attributed to the day in full. Real gaps always take precedence over `missing_usage`.
- **`missing_usage`** ("some answers have no figures"): the harness emitted one or more responses without native token counts (for example, Antigravity `PLANNER_RESPONSE` steps that omit usage fields), with no other gap. Measured numbers stay and are shown as totals with this note. No count of `missing_usage` notices is reported, because `rl usage daily` diagnostics are not yet scoped per day.

When multiple issues occur for one harness on a day, Slime Mold selects the highest-precedence code in this order:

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
- `attribution_incomplete`: Slime Mold's launch records or dispatch store had a read error during a refresh reflected in the retained report.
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
