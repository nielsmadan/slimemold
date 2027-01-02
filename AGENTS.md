# AGENTS.md

This file is the canonical coding-agent guidance for slimemold.

## Project

Slime Mold runs a fleet of coding agents on one Mac: the `slimemold` Python CLI (sync of agent
definitions into bellhop launch entries, the scheduler clock, nudge, health and self-check) and a
Rust deploy watchdog with a kill switch in `watchdog/`. [Commands](docs/user/commands.md) and
[Configuration files](docs/user/configuration-files.md) are the user-facing contract and `README.md`
the short introduction for newcomers;
the [documentation map](docs/overview.md) links the rest.

A feature is done when a new installation can use it with working defaults and its own choices.
If users would have to copy files from another installation, ship what they need with Slime Mold.

## Commands

```sh
just setup            # uv sync --all-groups and lefthook install
just check            # check-python (check-static + coverage) and check-watchdog
just check-static     # ruff lint, ruff format check, strict mypy
just test             # pytest -n 6 --dist loadgroup -q (SLIMEMOLD_TEST_WORKERS or just workers=N test)
just test-sandbox     # parallel suite excluding host_capability tests (runs inside an outer OS sandbox)
just test-host        # only host_capability tests (nested sandbox-exec and os.setpriority; run unsandboxed)
just coverage         # parallel suite with combined branch coverage; fails under 80%
just check-watchdog   # cargo fmt --check, clippy -D warnings, cargo test (in watchdog/)
just format           # ruff format and cargo fmt (writes)
just build            # sdist, then the wheel built from it
just check-dist       # build, then install each archive in a fresh venv and smoke-test it
just release          # cut a release with curtains (--dry-run previews)
```

The pre-push hook runs `just check-static` through `curtains run`, the tests with the real nono
(GitHub's machines have none) and `just check-watchdog`. Pushing needs `curtains` on `PATH`;
`just release` can then skip the static check. The full suite runs in CI on every pull request, on
Ubuntu and macOS; run `just coverage` yourself only when a change needs it earlier. Inside an outer
OS sandbox where `host_capability` tests cannot run, verify with `just check-static`,
`just test-sandbox`, and `just check-watchdog`, do not push, and hand over the branch and full
commit SHA for an unsandboxed push after reviewing the full diff.
Direct `uv run --locked pytest tests/<file>.py -q` runs stay sequential without xdist startup cost;
`SLIMEMOLD_TEST_WORKERS=0` (or `just workers=0 test` / `just workers=0 coverage`) also disables
parallelism. CI runs `check-python` on Ubuntu and macOS, the watchdog on macOS only when
`watchdog/` or `ci.yml` changed, and `check-dist` on macOS for pushes to `main`, the OS of the
release workflow's verify job. That job runs the workflow checkout's recipes
against the tagged `release-source` tree (`just --justfile ../Justfile --working-directory .`).
`scripts/release.py` is the stdlib-only helper the release policy (`scripts/release.json`) and
workflow call, covered by `tests/test_release.py`.

## Layout

`src/slimemold/` is organised into workflow packages, with thin top-level shims only for kept entry
points (`__main__.py`, `cli.py`, `launch.py`, `launcher.py`, `antigravity_launch.py`,
`antigravity_hook.py`, `antigravity_exit_hook.py`, `claude_host.py`, `codex_host.py`,
`codex_tool.py`, `fork_pane.py`, `launch_records.py`, `leftover_alerts.py`, `pi_shutdown.py`,
`pi_confirm.py`) and `adapters/pi.ts` kept in place. `tests/test_layout_rules.py` rejects any module
or test outside these folders and enforces the acyclic cross-folder dependency rules defined in
`scripts/layout_map.json`; `tests/test_kept_entrypoints.py` verifies every kept name on an
installed wheel build. `scripts/migrate_layout.py` converts open branches using
`scripts/layout_map.json`.

- `src/slimemold/cli.py` and `commands/`: `cli.py` is the parser and dispatch entry point only.
  Command handlers live in `commands/` (`common.py`, `sync.py`, `clock.py`, `clock_jobs.py`,
  `clock_service.py`, `clock_exec.py`, `cycle.py`, `restart.py`, `providers.py`, `sessions.py`,
  `spores.py`, `jobs.py`, `poll.py`, `poll_rounds.py`, `work.py`, `diagnostics.py`, `pace_cli.py`,
  `cleanup_cli.py`, `resource_cli.py`, `launch.py`, `rules.py`, `self_install.py`, `usage_cli.py`, `standards_cli.py`, `watches.py`).
- `runtime/`: zero-dependency runtime, storage and process primitives (`_build.py`, `bindings.py`,
  `bounded_run.py`, `callboard_routes.py`, `child_runs.py`, `events.py`, `files.py`, `launch_records.py`,
  `launch_stages.py`, `layout.py`, `leftover_sessions.py`, `log_rotate.py`, `process_group.py`,
  `resource_sample.py`, `darwin_proc.py`, `self_exit.py`, `session_dirs.py`, `store.py`).
  `store.py` is the append-only run history (`history.sqlite3`). `launch_stages.py` owns the
  injected argument vector, which `spores/origin_observer.py` must recognize.
- `config/`: `sync.py` renders launch entries and reads the operands back out of one
  (`launch_operands`, for both the wrapper and the `slimemold launch` form); `service_policy.py` reads
  `/etc/slimemold/clock.toml` and the pause marker; `clock_install.py` discovers the installed
  LaunchAgent; `clock_service.py` parses `clock-service.toml`, renders/writes LaunchAgent plists,
  and checks for conflicting loaded jobs; `launcher_file.py` reads the launcher TOML file; `sandbox_tools.py`
  holds the folders and rules each sandbox tool name stands for; `rule_source.py` and
  `rule_store.py` back rule sync (`commands/rules.py`). `recipient_list.py` is the only reader of
  who the clock may message: an installed `recipients.toml`, else the sync config's key; a damaged
  file raises and never falls back. A service run is bounded by `ceiling()`: the administrator's
  list, or without one the installed file, which must then exist. A policy without a list leaves
  `administrator_list` `None`, which never means "no limit".
- `scheduler/`: `tick.py`, `schedule.py`, `journal.py`, `clock_io.py`, `nudge.py`,
  `dm_recovery.py`, `supervisor.py` and `supervisor_state.py`.
- `fleet_cycle/`: `cycle.py` is `cycle status`; `cycle_shutdown.py` asks every bound session to
  save and exit and `cycle_start.py` starts them again, both over the record in `cycle_record.py`;
  `cycle_gate.py` decides who may run them by hand; `cycle_request.py` reads a shutdown request
  from the pause marker, which the paused service tick serves; `cycle_request_start.py` is the note
  of a served request and the steps by which the ticks after the pause start that shutdown's agents
  once. `cycle_force.py` is the only code that ends another session by force (`cycle.forced.json`);
  each forced end is a `cycle-forced` event in the run history, which `diagnostics/alerts.py` turns
  into a message. `restart.py` is `slimemold restart`, over the scheduled restart's own
  `tick.Dispatch` and the forced end of `cycle_force.py`; it holds the cycle lock throughout and
  the tick lock for one group at a time. `restart_record.py` is its record (`restart.json`), from
  which `scheduler/tick.py` finishes a restart whose command died; nothing goes into the journal's
  own files, so that earlier builds still read them. `restart_health.py` reports restart health.
- `providers/`: `provider_record.py` is `provider-out.json`: what is out, and which agents the last
  render moved or left without a command. `placement.py` shares the agents whose own provider is
  out among the others and takes plain values only; `provider_out.py` renders the places under the
  record's lock; `provider_plan.py` words `provider status`; `provider_switch.py` decides whom
  `provider out` and `back` restart or start, and `fleet_cycle/restart.py` carries that out, with
  `--force` also the forced end. `provider_started.py` keeps since when each entry has named which
  provider, which tells on what a Pi session was launched; every writer of the entries goes through
  its `changing`. `provider_return.py` lets the clock put agents back at the given time from the
  entries of the last render; it must never read the definitions. `Services.provider_hold` is the
  one check whether an agent waits, and it raises when the record is unreadable.
  `Services.request_start` makes it for every start that goes through it. The resource monitor's
  launch and the wake for unreached messages do not: their checks in `commands/` are the only ones,
  and so is the one before a restart notice in `scheduler/tick.py`. `bellhop_reason.py` asks the
  installed Bellhop whether it knows `unavailable`; no other code may write that key. Subscription
  pacing and nightly moves live alongside them (`pace.py`, `pace_config.py`, `pace_notices.py`,
  `pace_notice_config.py`, `pace_move.py`, `pace_placement.py`).
- `sessions/`: live sessions, attach, forks and the launcher core. `attach_picker.py` is the picker
  bare `slimemold attach` shows on a terminal (ranking, key handling and rendering as functions
  around a thin raw-mode loop; `terminal.py` keeps its numbered menu off a terminal).
  `attach_start.py` starts one configured agent for `slimemold attach` (wired in
  `commands/sessions.py`) under the same caller gate and the cycle lock, which it holds for the
  start and its wait. `recorded_sessions.py` is `sessions --recorded`: it lists sessions only from
  IDs Slime Mold stored (launch records and the dispatch store), because its reader deletes
  sessions; a doubtful row is left out and named in `problems`. `session_capture.py` holds shared
  fork capture verification, private directory creation, sealing, second look and `discard`
  (including multi-file conversations); harness-specific lookup and cut rules live in
  `adapters/claude/claude_capture.py` (128 MiB), `adapters/pi/pi_capture.py` (128 MiB, active
  branch walk over v3 entries) and `adapters/codex/codex_capture.py` (128 MiB, `state_5.sqlite`
  lookup and `history_base` chain join; refuses conversations with a compressed `.zst` part).
  Refusals never carry transcript content; the caller passes every harness home (Antigravity's
  included) and a protected destination, and the required `allow` callback runs after locating each
  transcript file and before opening it. `fork_start.py` is `slimemold fork start` (record written
  before the pane under one lock; `fork_pane.py` is what the pane runs first). `fork_attach.py` is
  `slimemold attach NAME --fork` (capture, Ringleader's copy, fork start and attach under one lock;
  a `.source` file beside the fork's record locates a running fork again; `earlier_sessions.py`
  finds ended sessions from `launches/` for fallback). `side_session.py` is
  `slimemold attach NAME --side [--topic TEXT]` (fresh empty side session beside the agent, using
  the launcher's `--side` forms, with records and read-only discovery in `side_records.py`).
  `launch.py` is the one
  route that starts a harness ([docs](docs/launcher.md)), `launcher.py` holds the start check and
  the arguments of Claude, Codex and Pi, `launch_retention.py` prunes launch records and child run logs,
  `leftover_inventory.py` inspects leftover sessions, and `private_terminal.py` manages private
  tmux terminals. `tests/fixtures/launch_fixture.py` runs the launcher end to end in a disposable
  runtime with recorders in place of the harnesses.
- `spores/`: dispatch store (`dispatch.py`, `dispatch_observation.py`), `spore_levels.py`,
  `spore_start.py`, `spore_list.py`, `accept_merges.py`, `failed_start.py`, `retirement_record.py`, the `attempt_*.py`
  lifecycle controllers and Antigravity origin handoff (`origin_observer.py`, `origin_terminal.py`,
  `origin_control.py` — the only code that types into a spore's private terminal;
  `attempt_origin_shutdown.py` is `spore close` and `spore retire` for a configured attempt, and
  `attempt_origin_idle.py` decides whether the spore is idle; [docs](docs/origin-handoff.md)).
  `spore_sandbox.py` starts a spore in its sandbox. `nono_profile.py` decides, without I/O, what a
  spore in nono may do; `nono_sandbox.py` finds and checks its folders and hands the profile over in
  a pipe, never as a file, because a spore running at the same time could change a file.
- `reviews/`: `poll.py` holds the GitHub poll's config and rules; `github.py` fetches the snapshot;
  `claims.py` records PR ownership; `poll_memory.py` carries findings across runs (`poll.json`);
  `pull_list.py` builds `pulls.json`; `releases.py` keeps `releases.json`, which the digest reads;
  `stale_pulls.py` holds stale-PR rules and parking
  (`parked.json`); `poll_stale.py` words stale-PR notices (`poll-stale.json`, sent from
  `commands/poll_rounds.py`); `poll_worker.py`, `poll_worker_live.py` and `poll_worker_send.py`
  route spore PR findings; `poll_delivery.py`, `poll_idle.py`, `poll_silent.py`, `poll_ready.py`, `poll_red_reminders.py`, `poll_releases.py`, `poll_stalled.py`, `poll_tasks.py`,
  `poll_updates.py`, `poll_workflows.py`, `stalled_probe.py`, `reviewed_merges.py`, `task_list.py` and `updates.py`
  handle the remaining poll rounds. `work.py` builds read-only `slimemold work`; `waiting.py` holds
  what waits for the maintainer (`waiting.json`), read by `work`.
  `waiting_pushed.py` records which of those pushes are on GitHub and whether the task's owner was
  told (`waiting-pushed.json`), apart from `waiting.json` so that an older build cannot drop it;
  `commands/waiting_push.py` reads the branches and sends, through `commands/waiting_message.py`,
  which trial answers use too.
  `waiting_pushes.py` finds the pushes a waiting task's text asks the maintainer for. That text is
  untrusted: a command is always rebuilt from parsed parts, and Git runs in the named clone only
  through `spore_checkout.git`.
- `diagnostics/`: `health.py` and `selfcheck.py` produce the contract documents; `queries.py`,
  `trace_links.py` and `triggers.py` query run history; `alerts.py` words alerts and runs the
  room's sender; `alert_copies.py` remembers fault alert copies (`alert-copies.json`, sent via
  `copy_faults` in `commands/clock_jobs.py`); `leftover_alerts.py` and `leftover_coverage.py`
  report leftover-session alerts; `digest*.py` build the daily digest; `resource_*.py` implement
  machine resource monitoring (`commands/resource_cli.py` is its CLI; `resource_policy.py` is the
  only reader of `resources.toml` and judges disk space); `usage_config.py`,
  `usage_runner.py`, `usage_attribution.py`, `usage_aggregate.py` and `commands/usage_cli.py`
  implement `slimemold usage refresh` and `slimemold usage report` (a timed daily rule `usage.toml`
  spawns a detached bounded `rl usage daily` refresh for one closed day, joins
  `(harness, native session ID)` against `launches/`, `attached-sessions/`, `child-runs/` and
  `dispatch.sqlite3`, and atomically
  replaces `usage-report.json` with at most 30 closed days; `docs/usage-report-schema.md` pins the
  JSON contract); `standards_config.py`, `standards_runner.py`, `standards_store.py` and
  `commands/standards_cli.py` implement `slimemold standards` (`standards.toml` rule, bounded check
  runner, atomic `standards.json` store with separate check and store locks, and read-only table /
  `--json` projection); `cleanup_*.py` and `commands/cleanup_cli.py` implement `slimemold cleanup`
  (`cleanup.toml` rule; `cleanup_run.py` decides and deletes, `cleanup_use.py` finds what is in use,
  `cleanup_git.py` and `cleanup_github.py` judge a worktree, `cleanup_artifacts.py` recognizes build
  output, `cleanup_tree.py` measures and removes, `cleanup_store.py` keeps the records). It fails
  closed: a check that cannot be made keeps the folder. Git reads there use no optional locks and a
  throwaway index. Never run `git worktree prune`.
- `jobs/`: scheduled (`cron`) and command-triggered (`[trigger]`) autonomous agent jobs over
  `dispatch.sqlite3` (`job_*` additive tables; `spores/job_links.py` keeps `spores/` acyclic):
  `definitions.py` loads `jobs/AGENTS.md` and `jobs/<name>/{job.toml,brief.md}` (excluding
  Antigravity profiles), `store.py` owns the `job_*` schema and fenced watcher updates,
  `finish.py` records `slimemold job finish`, `force_end.py` handles fail-closed limit
  termination, `runner.py` drives the single-run watcher lifecycle, `triggers.py` runs bounded
  trigger commands, `alerts.py` records history events and delivers fault alerts, and
  `scheduler.py` wires orphaned watcher recovery, schedule catch-up, and trigger polling into
  `commands/clock.py`.
- `watches/`: default-off temporary built-in watches (`pr-merged`, `release-published`, and
  `installed-version`) over dedicated private `<state_dir>/watches.sqlite3` + `watches.lock`:
  `config.py` parses local `watches.toml`, `caller.py` verifies live Bellhop bindings, process
  ancestry, configured named agents, and non-spore status, `store.py` manages the private watch
  registry and terminal verdicts, `checks.py` runs bounded `installed-version` commands and direct
  GraphQL GitHub reads via `reviews/github.py` without raw output or ambient credentials, and
  `scheduler.py` wires `installed-version`/expiry/keyed Bellhop delivery into `commands/clock.py`
  and bounded GitHub watch evaluation into applied `commands/poll.py`.
- `install/`: standalone zero-dependency version installer and offline recovery (`model.py`,
  `fetch.py`, `ops.py`, `cli.py`, `__main__.py`, and hash-pinned `build-requirements.txt`),
  separately pinnable by git tree hash and runnable directly via `python3 -I <dir>` with no outer
  files or installed `slimemold` (`commands/self_install.py` exposes it as `slimemold self`).
- `adapters/`: harness-specific hosts, hooks, capture, spawn and transport code in
  `adapters/claude/`, `adapters/codex/`, `adapters/pi/` (plus the shipped Pi extension
  `adapters/pi.ts`), `adapters/antigravity/` (including `antigravity_profile.py`), and shared
  `adapters/child_io.py`. Harness subpackages never import each other.
- `watchdog/`: standalone Rust crate, toolchain pinned in `rust-toolchain.toml`; its launchd plist
  and example config live beside it. It builds two programs: `watchdog`, and `slimemold-fleet`
  (`src/fleet.rs`), the administrator's command that writes and removes the pause marker as root.
  The latter runs as root from fixed paths, so give it no override, test mode or configured command.
- `tests/`: mirrors the workflow folders (`runtime/`, `scheduler/`, `config/`, `spores/`,
  `sessions/`, `adapters/{claude,codex,pi,antigravity}/`, `fleet_cycle/`, `providers/`, `reviews/`,
  `diagnostics/`, `jobs/`, `watches/`, `install/`, `commands/`), plus shared helpers in `tests/fixtures/` and root cross-cutting
  suites (`test_layout_rules.py`, `test_kept_entrypoints.py`, `test_installation_independence.py`,
  `test_release.py`, `test_tool_isolation.py`). `tests/adapters/pi/pi-adapter.test.mjs` and
  `tests/adapters/pi/pi-join.test.mjs` run from `tests/adapters/test_lifecycle_recovery.py` and are
  skipped without Node 22.18+. `tests/install/test_cli_and_units.py` requires the `openssl` CLI on
  `PATH` for its private TLS verification fixture. `tests/spores/test_nono_sandbox.py` starts spores
  in a real nono and skips that test without one, so run it on a Mac with nono after a change there. `tests/fixtures/pty_driver.py` runs code on a pseudo-terminal and
  reads the screen through a small emulator that fails on any text written past the last column.

## Conventions and gotchas

- Python 3.13, standard library only at runtime (`dependencies = []`). Ruff at 100 columns,
  strict mypy over `src` and `tests`, pytest turns warnings into errors.
  `tests/conftest.py` puts stand-ins for the harnesses and for `stagedoor`, `callboard`, `bellhop`
  and the other tools Slime Mold runs first on PATH, and a test that calls one fails. Give a test
  its own fake instead. `HOME` is an empty directory unless a test sets it.
  The fixture also models a missing clock policy, cleanup grant and service config. Set
  `service_policy.installed_policy` in tests that need a policy, or pass a temporary root to
  `read_policy` and `cleanup_monitor`. Child processes need their own fixtures.
- The watchdog never imports or links Slime Mold code. [docs/health-contract.md](docs/health-contract.md)
  is the whole interface between them: a compatible addition keeps `schema_version`, anything else
  raises it, and both sides change together.
- Refusing is the safe default: self-exit, the pause check and `policy start-check` fail closed
  on stale, ambiguous or unverifiable evidence. Do not add fallbacks that guess.
- Health and history report only what was observed. A gap or a missing row is unknown, never
  proof that nothing ran.
- Nothing private in the repo: no hostnames, personal paths, account names or client details;
  examples use made-up names.
- `CHANGELOG.md` is written by `curtains` at release time; never edit it by hand.

Never run `just release`, tag, publish or install anything globally unless the user asks.
