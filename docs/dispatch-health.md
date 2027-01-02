# Dispatch snapshots and lifecycle helpers (contributors)

This document keeps the contributor Python APIs for reading spore attempts from
`dispatch.sqlite3` and for drop/shutdown lifecycle hooks called outside `src/slimemold/spores/`. For
user-facing instructions and commands, see [Spores and levels](user/spores-and-levels.md) and
[Commands](user/commands.md).

## Reading dispatch attempts for health

Call `slimemold.spores.attempt_snapshot.read_snapshot(clock_dir)` before observing launch files and
processes. It reads a consistent inventory from `dispatch.sqlite3` and returns `version` and
`attempts`. A cleanly absent store returns an empty inventory with the version
`{"incarnation":"absent","revision":0}`. An initialized empty store has a version of its own. An
unreadable, inconsistent, changing or unsupported store returns `None`. A sidecar without its
database also makes the evidence unavailable.

The dispatch store uses SQLite's default rollback journal. A writer that opens with
`BEGIN IMMEDIATE` can take its lock and still fail at `COMMIT` with `SQLITE_BUSY` while a reader
holds the database. A write that must land, such as recording a finish, opens with
`BEGIN EXCLUSIVE` and retries within a time limit.

Each row names the task as `project/task`, the attempt ID, the launch key (agent, harness, launch
ID), and the pinned members by role. Each member carries its nonce and the PID and start time for
its owner and child. Pi uses a null child. Before pinning, the launch key is null and the members
map is empty. `start_marked` records a durable launcher start intent. `state_at` is null except
when `state` is `finish_requested` and an acceptance row exists, in which case it holds
`accepted_at`. A finished or exited attempt also includes `finish_receipt` with its finish receipt.
A retirement adds a separate `retirement` field (`requested`, `accepted`, or `exited`) without
changing that projection or making the attempt eligible for workload cleanup through
finished-dispatch evidence.

Each row also carries `lead`, the agent that dispatched the task, and `pulls`, the pull requests
the attempt currently holds from `attempt_pulls` (claimed with `spore claim` or transferred from a
retired or dropped attempt), as `{"repo": "owner/widgets", "number": 12}` with the
repository in lower case, ordered by repository and number. `pulls` is empty before the first claim,
and a dropped or finished (without a drop) attempt keeps its claims until a successor attempt
takes over an eligible claim. They say who currently holds a pull request, not whether that session
still runs. A claim with an invalid repository or number, or one whose attempt is missing, makes the
whole snapshot unavailable. `dropped` is true once the lead recorded a drop for the attempt, which
the `state` does not show before the attempt finishes.

When a pull request claim transfers from an eligible attempt (retired, even while still running, or
dropped without acceptance) to a successor, the writer deletes the previous row from `attempt_pulls`,
inserts the successor's row (so existing `BEFORE INSERT` acceptance and retirement triggers continue
to run), and appends a history row to the additive `STRICT` table `attempt_pull_transfers` (`id`,
`repo`, `number`, `from_attempt_id`, `to_attempt_id`, `transferred_at`, supporting chained
transfers). Active routing in
`attempt_snapshot`, `spore_list`, `accept_merges`, and `poll_worker` reads only `attempt_pulls`,
keeping transfer history separate. On rollback to a previous build, `user_version` stays `1`, the
previous build sees the current holder in `attempt_pulls`, and prior drop, finish, and acceptance
records remain readable (while the superseded holder's earlier claim is no longer shown under the
single-holder key).

The `start` field is null until a launcher records its intent. It then contains `agent`, `harness`,
the stored `token`, and `roots` keyed by launcher role. Each recorded root gives the launcher PID
and start time. A partial Codex launch may have only a server root. If spawning raises before the
launcher persists the roots, the map can be empty even while the server is running. For Codex the
token is the eight-character launch ID. For Pi and Claude it is the full attempt ID in hex, which
corresponds to the native UUID. Their member files have a separate launch ID. When a failed Codex,
Pi or Claude start has no pinned launch, a verified retirement is stored in the additive
`attempt_unpinned_retirements` table (keeping `user_version` at `1`) and projected as
`failed_start_retirement: "exited"`.

For OpenCode, `attempt_opencode` holds the start and readiness evidence together. The token is the
full attempt ID, `roots.opencode` identifies the private tmux server, and the `opencode` member
identifies the pane as owner and the standalone OpenCode server as child. The server must have
an OpenCode parent in that pane's process tree. An injector can sit between the pane and the
OpenCode parent. The native root is `ses_ATTEMPT`. Additive optional tables keep `user_version`
at `1` so earlier readers can still load the store and see other spores (and see an OpenCode
attempt as unobserved):

- `attempt_opencode_terminals` pins the private tmux socket path, device/inode, microsecond birth
  times for the tmux server, pane and OpenCode server, tmux session/pane IDs, and session name.
- `attempt_opencode_acceptances` stores accepted `--merged` / `--diagnosed` outcomes and installs
  `freeze_opencode_accepted_claims` on `attempt_pulls`.
- `attempt_opencode_finishes` stores the spore's finish receipt and report and installs
  `freeze_opencode_finished_drops` on `attempt_drops`.
- `attempt_opencode_shutdowns` tracks close requests (`submission` state `pending`, `submitting`,
  or `submitted`) and verified `exited_at`.
- `attempt_opencode_retirements` tracks live (`failed = 0`) and failed-start (`failed = 1`)
  retirements, `submission`, `queued_at`, and verified `exited_at`.

When `attempt_opencode` has a pinned pane but no observed OpenCode server yet, the snapshot row
adds `opencode_pane` so leftover checks track both the private tmux server and pane. In
`leftover_sessions`, a failed-start OpenCode attempt or an unpinned OpenCode terminal past its
readiness deadline reports `unbound` (with `task`, `lead`, and live `processes`); a finished
OpenCode attempt still alive past the finish grace window reports `finished` (with
`finish_receipt`); and any live pinned process (`tmux`, pane, or server) on an attempt marked
`verified_exit`, `retirement == "exited"`, or `failed_start_retirement == "exited"` reports
`dispatch_exit_conflict`. Once every pinned
process is gone, the attempt clears cleanly and `recorded_sessions` and `spore list --json`
report the verified exit and `exited_at`.

The `readiness` field is `unobserved` when no readiness row exists, `pending` while the exchange is
incomplete, `failed` after a recorded failure, or `verified` after confirmed delivery and answer.
The adjacent `readiness_deadline` is the row's absolute deadline in Unix seconds, or null when no
row exists. A consumer can recognize an expired pending exchange by comparing its observation time
to this deadline. Only verified readiness publishes a native session ID. Reading these fields
leaves launcher and readiness records untouched, including after a deadline passes.

| State | Evidence |
| --- | --- |
| `unknown` | Readiness has yet to establish ownership, or it failed. The native session ID is null. |
| `live` | A delivered startup challenge and verified answer identify the full native session at readiness. Health must match current processes independently. |
| `finish_requested` | A durable finish receipt exists. Processes can still be running during shutdown. |
| `verified_exit` | Exit verification recorded all pinned process generations gone. |

After collecting health evidence, compare `read_version(clock_dir)` with the original snapshot's
entire version. A failed read or different token gives incomplete coverage. The recheck reads file
metadata only and is meaningful after a successful snapshot. Treat the token fields as opaque and
compare for equality. An atomic replacement changes the file identity. Commits from older writers,
in-place rewrites, and WAL changes also invalidate the token. The reader opens SQLite only on
private copies, leaving source files and sidecars untouched. The producer returns unavailable if
SQLite cannot checkpoint the entire copied WAL, including when a reset leaves unused frames at its
end. The database and WAL together must fit within the 64 MiB snapshot limit. Restore a WAL database
and its matching sidecars together with writers stopped.

## Spore lifecycle helpers

- **`slimemold.spores.attempt_drop.observe_drop(directory, task)`:** matches the attempt, project,
  task and lead to verify a drop decision referenced by a spore's `dropped` finish report.
- **`slimemold.spores.attempt_shutdown.accept_pinned_shutdown`:** accepts a stored close request
  inside the launcher host's owner process. Its callback queues the close with the finish receipt
  as the idempotency key, coalesces repeats if the acknowledgment was lost, runs under the dispatch
  transaction, and must return before waiting for exit or calling back into the store.
