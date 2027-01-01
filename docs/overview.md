# Documentation map

Slime Mold runs a fleet of coding agents on one Mac. It has two parts: the `slimemold` CLI
(`src/slimemold/`), which syncs agent definitions into bellhop launch entries and runs the
scheduler clock, nudge, run history, health and self-check; and the deploy watchdog
(`watchdog/`), a separate Rust service that judges each deploy and holds the kill switch.

- [README](../README.md): what Slime Mold is, its state and plan, and the parts of the factory.
- [User guides](user/README.md): all user guides and reference pages.
  [Getting started](user/getting-started.md) builds a first agent and a first spore from the files in
  [`examples/first-fleet`](../examples/first-fleet).
- [Commands](user/commands.md): every `slimemold` command with its options, output and exit codes.
- [Configuration files](user/configuration-files.md): every configuration file, its keys and rules.
- [JSON output](user/json-output.md): nested JSON schemas and event shapes for programs.
- [Dispatch snapshots and lifecycle helpers](dispatch-health.md): contributor Python APIs for reading `dispatch.sqlite3` and drop/shutdown hooks.
- [Installer internals](install.md): contributor notes and site-wrapper calling form for `src/slimemold/install/`; for users, see [Updating and rolling back](user/updating-and-rolling-back.md).
- [Clock service internals](clock-service.md): contributor notes and injector descriptor contract for `slimemold clock`; for users, see [Schedules and the clock](user/schedules-and-the-clock.md#4-run-the-clock-as-a-service) and [the clock-service file](clock-service.example.toml).
- [Health contract](health-contract.md): the commands and documents the watchdog reads; the only
  interface between the two parts.
- [Daily token-usage report schema](usage-report-schema.md): the versioned JSON contract printed by
  `slimemold usage report --json`, including visible states, attribution rules, and fixed vocabularies.
- [Launcher internals and wrapper API](launcher.md): the three launch stages, fork/side argv shapes, and Python APIs for custom wrappers; [the launcher file](launcher.example.toml) with every key. For users, see [Secrets](user/secrets.md), [Sandboxes and private projects](user/sandboxes-and-private-projects.md), and [Agent programs](user/agent-programs.md).
- [Codex restart isolation](codex-restart.md): how a Codex steward launch is set up, approved and
  restarted.
- [Original native session handoff](origin-handoff.md): how a wrapper's first native
  root is bound to a dispatch attempt, and how the worker answers, finishes and ends.
- [Watchdog](../watchdog/README.md): how it judges a deploy, alerts, the kill switch, config and
  installation.
- [AGENTS.md](../AGENTS.md): commands, layout and conventions for working on the code.
- [Changelog](../CHANGELOG.md): released versions, written by `curtains`.

Open work: cadet project `slimemold`.
