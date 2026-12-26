# AGENTS.md

This file is the canonical coding-agent guidance for slimemold.

## Project

Slime Mold runs a fleet of coding agents on one Mac: the `slimemold` Python CLI (sync of agent
definitions into bellhop launch entries, the scheduler clock, nudge, health and self-check) and a
Rust deploy watchdog with a kill switch in `watchdog/`. `README.md` is the user-facing contract;
the [documentation map](docs/overview.md) links the rest.

## Commands

```sh
just setup            # uv sync --all-groups and lefthook install
just check            # check-python (check-static + coverage) and check-watchdog
just check-static     # ruff lint, ruff format check, strict mypy
just test             # pytest -q
just coverage         # the suite with branch coverage; fails under 80%
just check-watchdog   # cargo fmt --check, clippy -D warnings, cargo test (in watchdog/)
just format           # ruff format and cargo fmt (writes)
just build            # sdist, then the wheel built from it
just check-dist       # build, then install each archive in a fresh venv and smoke-test it
just release          # cut a release with curtains (--dry-run previews)
```

The pre-push hook runs `just check-static` and `just coverage` through `curtains run`, so pushing
needs `curtains` on `PATH` and lets `just release` skip checks the push already passed;
`just check-watchdog` runs unwrapped after them. CI runs `check-python` on Ubuntu, the watchdog on
macOS only when `watchdog/` or `ci.yml` changed, and `check-dist` on macOS for pushes to `main`,
the OS of the release workflow's verify job. That job runs the workflow checkout's recipes
against the tagged `release-source` tree (`just --justfile ../Justfile --working-directory .`).
`scripts/release.py` is the stdlib-only helper the release policy (`scripts/release.json`) and
workflow call, covered by `tests/test_release.py`.

## Layout

- `src/slimemold/`: the CLI. `cli.py` dispatches; `sync.py` renders launch entries; `tick.py`,
  `schedule.py`, `journal.py` and `clock_io.py` are the clock; `nudge.py`; `store.py` is the
  append-only run history (`history.sqlite3`); `health.py` and `selfcheck.py` produce the
  contract documents; `service_policy.py` reads `/etc/slimemold/clock.toml` and the pause marker.
  `recipient_list.py` is the only reader of who the clock may message: an installed
  `recipients.toml`, else the sync config's key; a damaged file raises and never falls back.
  A service run is bounded by `ceiling()`: the administrator's list, or without one the installed
  file, which must then exist. A policy without a list leaves `administrator_list` `None`,
  which never means "no limit".
  `alerts.py` words the alerts and runs the room's sender. `alert_copies.py` decides which agent gets a
  copy of a fault alert and remembers it (`alert-copies.json`): every place that sends a fault to the
  room also adds it to the run's `faults` list, which it is handed, and `copy_faults` in `cli.py`
  sends the copies once the run is recorded.
  `work.py` builds what `slimemold work` prints from the task command of `work.toml`, the pull
  request list, the dispatch store and the session view, and only reads.
  `usage_config.py`, `usage_runner.py`, `usage_attribution.py`, `usage_aggregate.py` and
  `usage_cli.py` implement `slimemold usage refresh` and `slimemold usage report`: a timed daily
  rule (`usage.toml`) spawns a detached bounded `rl usage daily` refresh for one closed day outside
  notification delivery, joins `(harness, native session ID)` against `launches/` and
  `dispatch.sqlite3`, and atomically replaces `usage-report.json` (at most 30 closed days).
  `docs/usage-report-schema.md` pins the JSON contract.
  `waiting.py` holds what waits for the maintainer: the poll collects it (`waiting.json`), and
  `work` and the digest read it through the same function.
  `recorded_sessions.py` is `sessions --recorded`: it lists sessions only from IDs Slime Mold stored
  (launch records and the dispatch store), because its reader deletes sessions. A doubtful row is
  left out and named in `problems`.
  `poll.py` holds the GitHub poll's config and rules as functions over a snapshot and what was
  remembered; `github.py` fetches the snapshot; `claims.py` records which agent a pull request
  belongs to; `poll_memory.py` carries one run's findings into the next (`poll.json`) and queues
  what still has to be delivered. `pull_list.py` builds the list `slimemold pulls` prints (`pulls.json`) and
  what each pull request waits for, from the poll's snapshot and memory. `stale_pulls.py` holds the
  rule for a stale pull request and the parking (`parked.json`), joined to that list when it is shown.
  `poll_stale.py` decides which agent is told about which stale pull request, words the message and keeps
  what was told (`poll-stale.json`); the sending is in `cli.py`. `poll_worker.py` decides from the dispatch snapshot whether a
  finding belongs to a worker, reads Bellhop's receipt and keeps `poll-workers.json`;
  `poll_worker_live.py` checks that the worker still runs and has one route;
  `poll_worker_send.py` takes one finding through the checks, the send and the three-run rule,
  over the commands `cli.py` hands it.
- Fleet cycle: `cycle.py` is `cycle status`; `cycle_shutdown.py` asks every bound session to save
  and exit and `cycle_start.py` starts them again, both over the record in `cycle_record.py`;
  `cycle_gate.py` decides who may run them by hand; `cycle_request.py` reads a shutdown request
  from the pause marker, which the paused service tick serves; `cycle_request_start.py`
  is the note of a served request and the steps by which the ticks after the pause start that
  shutdown's agents once. `attach_picker.py` is the picker bare `slimemold attach` shows on a
  terminal (ranking, key handling and rendering as functions around a thin raw-mode loop;
  `terminal.py` keeps its numbered menu off a terminal). `attach_start.py` starts one configured
  agent for `slimemold attach` (wired in `cli.py`) under the same caller gate and the cycle lock,
  which it holds for the start and its wait. `cycle_force.py` is the only code that ends another
  session by force (`cycle.forced.json`); each forced end is a `cycle-forced` event in the run history,
  which `alerts.py` turns into a message.
- Restart now: `restart.py` is `slimemold restart`, over the scheduled restart's own `tick.Dispatch` and the
  forced end of `cycle_force.py`; it holds the cycle lock throughout and the tick lock for one group at a
  time. `restart_record.py` is its record (`restart.json`), from which `tick.py` finishes a restart whose
  command died; nothing goes into the journal's own files, so that earlier builds still read them.
- Providers that are out: `provider_record.py` is `provider-out.json`: what is out, and which agents
  the last render moved or left without a command. `placement.py` shares the
  agents whose own provider is out among the others and takes plain values only; `provider_out.py`
  renders the places under the record's lock; `provider_plan.py` words `provider status`;
  `provider_switch.py` decides whom `provider out` and `back` restart or start, and `restart.py`
  carries that out, with `--force` also the forced end.
  `provider_started.py` keeps since when each entry has named which provider, which
  tells on what a Pi session was launched; every writer of the entries goes through its `changing`.
  `provider_return.py` lets the clock put agents back at the given time from the
  entries of the last render; it must never read the definitions. `Services.provider_hold` is the one check whether an agent waits, and it raises when
  the record is unreadable. `Services.request_start` makes it for every start that goes through it.
  The resource monitor's launch and the wake for unreached messages do not: their checks in `cli.py`
  are the only ones, and so is the one before a restart notice in `tick.py`.
  `bellhop_reason.py` asks the installed Bellhop whether it knows `unavailable`; no other code may write
  that key.
- Fork capture: `session_capture.py` holds the shared session verification, private directory
  creation, sealing, second look and `discard` (including multi-file conversations);
  `claude_capture.py` (128 MiB), `pi_capture.py` (128 MiB, active branch walk over v3 entries) and
  `codex_capture.py` (128 MiB, `state_5.sqlite` lookup and `history_base` chain join; refuses
  conversations with a compressed `.zst` part) supply the harness-specific file lookup and cut
  rules. Refusals never carry transcript content. The caller passes every harness home,
  Antigravity's included, and a destination whose permission bits keep other users from replacing
  the copy. The required `allow` callback runs after locating each transcript file and before
  opening it.
- Fork start: `fork_start.py` is `slimemold fork start`: it checks Ringleader's receipt, writes the
  notice and the record (`fork-starts/`), opens the pane and finds it again by a mark in a pane
  option. The record is written before the pane, under one lock, so a crash leads to a refusal and
  never to a second session. `fork_pane.py` is what the pane runs first.
- Fork attach: `fork_attach.py` is `slimemold attach NAME --fork`: capture, Ringleader's copy, fork
  start and attach in one call under one lock. A `.source` file beside the fork's record says which
  agent it came from; it is how the same command finds a running fork again, and it goes when the
  fork has ended.
- Launcher: `launch.py` is the one route that starts a harness ([docs](docs/launcher.md));
  `launcher_file.py` reads its TOML file, `launcher.py` holds the start check and the arguments of
  Claude, Codex and Pi, `antigravity_profile.py` checks the Antigravity home. `launch_stages.py`
  owns the injected argument vector, which `origin_observer.py` must recognize. `tests/launch_fixture.py`
  runs it end to end in a disposable runtime with recorders in place of the harnesses.
- Antigravity workers: `attempt_origin_shutdown.py` is `spore close` and `spore retire` for a configured
  attempt, `attempt_origin_idle.py` decides whether the worker is idle, and `origin_control.py` is the
  only code that types into a worker's private terminal ([docs](docs/origin-handoff.md)).
- Self-exit: `self_exit.py`, `claude_host.py`/`claude_hook.py`, `codex_host.py` and its
  `codex_*` modules, and the Pi extension `adapters/pi.ts` (shipped in the wheel).
- `watchdog/`: standalone Rust crate, toolchain pinned in `rust-toolchain.toml`; its launchd plist
  and example config live beside it.
- `tests/`: pytest per module; `pi-adapter.test.mjs` and `pi-join.test.mjs` run from
  `test_lifecycle_recovery.py` and are skipped without Node 22.18+. `pty_driver.py` runs code on a pseudo-terminal and reads the
  screen through a small emulator that fails on any text written past the last column.

## Conventions and gotchas

- Python 3.13, standard library only at runtime (`dependencies = []`). Ruff at 100 columns,
  strict mypy over `src` and `tests`, pytest turns warnings into errors.
  `tests/conftest.py` puts stand-ins for the harnesses and for `stagedoor`, `callboard`, `bellhop`
  and the other tools Slime Mold runs first on PATH, and a test that calls one fails. Give a test
  its own fake instead. `HOME` is an empty directory unless a test sets it.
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
