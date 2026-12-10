# Slime Mold

Run a fleet of coding agents on one machine: long-lived agents with their own memory, a task queue, messaging between agents, and limits and recovery so the fleet can work while nobody watches.

## Scope and goal

Slime Mold is the code that wires separate tools into a working fleet. Each of those tools does one job and is usable on its own; this repo connects them and adds what a fleet needs on top: rendering agent definitions into launch entries, a scheduler clock that restarts long-lived agents, and a deploy watchdog with a kill switch.

**Long-term goal:** someone can install Slime Mold on their own machine and have a working fleet within a few hours. It isn't there yet. It runs on one Mac, version 0.x, and parts still assume that machine: the watchdog's example config and install steps, and the launchers, LaunchAgent and deploy tooling it relies on, which live outside this repo.

**In this repo:** the `slimemold` CLI (sync and the scheduler), the watchdog in [`watchdog/`](watchdog/), and the [health contract](docs/health-contract.md) between them.

**Not in this repo:**

- **Your agents.** What each agent is (instructions, model, schedule) and what the long-lived agents remember belong in your own repos, kept private if they say anything about you or your work. `sync` reads a local checkout of the definitions.
- **The tools it builds on:** the harness CLIs (Claude Code, Codex, Pi), [bellhop](https://github.com/nielsmadan/bellhop) to start agents and deliver messages into their sessions, and [callboard](https://github.com/nielsmadan/callboard) for messages between agents.
- **Machine setup:** users, the wrappers that start each harness, and deployment. The sections below say what each command expects you to supply.
- **Anything private.** No hostnames, personal paths, account names or client details; examples use made-up names.

## Sync agent definitions

`slimemold sync` reads a local definitions checkout and renders launch entries for bellhop. It does not start a session. Put the machine-specific paths in `$XDG_CONFIG_HOME/slimemold/config.toml` (default: `~/.config/slimemold/config.toml`), or pass `sync --config FILE`:

```toml
agents_dir = "~/example/definitions"
prompt_dir = "~/example/prompts"
wrapper_dir = "~/example/bin"
bellhop_config = "~/.config/bellhop/config.toml"
default_cwd = "~/example/work"

[homes]
claude = "~/example/harness/claude"
codex = "~/example/harness/codex"
pi = "~/example/harness/pi"
```

Paths in this config can also be relative to its directory. Use a private directory for generated prompts. Point `bellhop_config` at the config the intended bellhop instance reads.

A directory containing `agent.toml` defines one agent. Its basename must be unique. Set `harness`, `model` (including the provider for Pi), and `effort`. Optional fields are `cwd` and `restart` (daily, local 24-hour `HH:MM`). Each `AGENTS.md` from the checkout root down to that directory contributes a layer to the prompt.

Each launch entry calls `fleet-<harness> MODEL EFFORT PROMPT_FILE` from `wrapper_dir`. For Codex's server command an additional `app-server` argument follows the prompt file. Supply these wrappers and prepare the working directories separately. Resync replaces only the marked block of bellhop entries; keep hand-written entries outside it. Removing a definition removes its entry but leaves its old prompt file on disk.

## Scheduler

To publish restart times, add `schedule_file = "jobs.schedule"` to the **top level** of the sync config and run `slimemold sync`. This replaces the generated file, including removing rows for retired agents. It doesn't start a clock or a session. Leave `schedule_file` unset to keep scheduling out of sync.

```sh
slimemold tick                     # preview: no writes or service calls
slimemold tick --help
```

By default an interactive tick reads `schedule_file` from the same config as sync. Select a config with `--config FILE` **or** a standalone schedule with `--schedule FILE`, not both. For isolated tests set `--state-dir DIR` as well, to separate the lock and records. An explicit `--apply` dispatches work. Run it against the intended Bellhop/Callboard instance: when using the sync config, apply rejects a mismatched `$XDG_CONFIG_HOME/bellhop/config.toml`.

Schedule files accept blank lines, full-line `#` comments, and one JSON object per job line (one job per agent). Sync marks its file with a comment header; the format is not strict JSON Lines. For example, `{"agent":"example","action":"launch","cron":"10 9 * * 1-5"}`. Actions are `launch` (skip while already running) and `restart`; no prompt files or shell commands are evaluated. The five numeric cron fields support wildcards, lists, ranges, and steps on wildcards/ranges. Sunday is 0. Day of month and day of week are ORed when neither starts with a wildcard. Bad rows are reported without suppressing valid jobs; a missing or unreadable schedule fails the tick.

Every five-minute tick looks at **local target minutes from −5 to +5 inclusive**, so a job can start early. It handles the first unfired minute per job per tick; a never-started slot is not replayed outside that window. An already-issued restart can finish for another 30 minutes: recovery only reconciles the recorded session and never sends a new exit request after the cutoff. The slot key contains the agent and local date/minute, so the repeated autumn hour doesn't repeat a completed slot. State defaults to `$XDG_STATE_HOME/slimemold/clock` (or `~/.local/state/slimemold/clock`). Each apply tick prunes slot files older than 24 hours, reporting individual cleanup failures without skipping healthy jobs. Slot events carry a machine-readable `status`, with a separate `session_id` or `reason`; fatal tick errors are JSON on stderr. An advisory file lock holds the tick PID; a dead holder releases it automatically. An applying tick takes the lock under a 30-minute self-deadline. An overlapping tick reports a busy or overdue lock rather than killing a PID from a file.

For a running agent, the clock records the old session ID **before** asking it to save and exit. It stores a no-ping Callboard DM, then rings only that session ID with a keyed, non-waking Bellhop pointer. The steward checks the pending record in its configured state directory, saves `memory.md` and `state/current.md`, and exits when safe. The clock sends due notices before waiting, polling one shared session inventory with backoff and a two-minute deadline per notified session. It never kills a steward. A partial inventory is not proof of exit. For Bellhop 0.1.1's ambiguous Codex “thread no longer listed” result, the clock checks the matching app-server PID in Bellhop's schema-3 binding store read-only; it defers when process exit cannot be confirmed. A DM or acknowledgment is not proof of exit. A later overlapping tick reconciles the journal with Bellhop; only a fresh, reachable binding earns a fired marker. Don't delete pending records to retry an ambiguous start.

Interactive restarts use the caller's joined Callboard identity as resolved from the process tree, not inherited session-ID overrides. Agents must be joined on Callboard under their configured names. No tokens or SSH agent are passed by the clock.

Service ticks (`--as-clock`) require a root-owned `/etc/slimemold/clock.toml` containing only `clock_recipients = ["example"]`. Its directory and file must not be writable by group or others. The account's normal sync config can narrow that list but cannot expand it. Preview checks recipients locally. Service mode uses the account's default config and state locations, ignores caller XDG overrides and refuses `--config`, `--schedule` and `--state-dir`. This constrains this CLI, not other same-user Callboard clients. Notices use the provisioned, route-less `slimemold-clock` participant and refer to a validated slot relative to the steward's own configured state directory.

The separate rc LaunchAgent is disabled and preview-only; neither installation nor activation is performed by sync. Its log rolls at 1 MiB at the start of a tick, retaining three backups.

## Development

```
just setup   # install dependencies and git hooks
just check   # lint, format check, type check, tests with coverage
just release # cut a signed release tag with curtains; GitHub Actions publishes it
```

`just release --dry-run` previews the version and changelog entry. The tag push runs `.github/workflows/release.yml`, which checks the tagged source and publishes the wheel, the sdist (with `uv.lock`) and `SHA256SUMS` as a GitHub release.

## License

[MIT](LICENSE)
