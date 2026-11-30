# Slime Mold

Run a fleet of coding agents on one machine: long-lived agents with their own memory, a task queue, messaging between agents, and limits and recovery so the fleet can work while nobody watches.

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

A directory containing `agent.toml` defines one agent. Its basename must be unique. Set `harness`, `model` (including the provider for Pi), and `effort`. Optional fields are `cwd` and `restart` (24-hour `HH:MM`, reserved for scheduling). Each `AGENTS.md` from the checkout root down to that directory contributes a layer to the prompt.

Each launch entry calls `fleet-<harness> MODEL EFFORT PROMPT_FILE` from `wrapper_dir`. For Codex's server command an additional `app-server` argument follows the prompt file. Supply these wrappers and prepare the working directories separately. Resync replaces only the marked block of bellhop entries; keep hand-written entries outside it. Removing a definition removes its entry but leaves its old prompt file on disk.

## Development

```
just setup   # install dependencies and git hooks
just check   # lint, format check, type check, tests with coverage
```

## License

[MIT](LICENSE)
