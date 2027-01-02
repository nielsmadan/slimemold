# Agent programs

> [!WARNING]
> Slime Mold is pre-alpha. It runs on one Mac today, and commands, files and formats change without
> notice.

This reference page compares what differs between Claude Code, Codex, Pi, Antigravity and OpenCode
when Slime Mold launches them. It runs no commands and changes no files.

**You need:**

- familiarity with `harness`, `agent.toml`, `config.toml` and `launcher.toml` from
  [Getting started](getting-started.md) and [Agents](agents.md). If you want to change how secrets
  are passed to these programs, read [Secrets](secrets.md).

> [!NOTE]
> This page is written from the Slime Mold code alongside the Claude Code runs in
> [Getting started](getting-started.md) and [Agents](agents.md) (Claude Code 2.1.355, tmux 3.8,
> Bellhop 0.7.0, Callboard 0.8.0 and Hooklinesinker 1.10.0). Codex, Pi, Antigravity and OpenCode
> with real logins were **not** run when writing this page.

## At a glance

| | Claude Code | Codex | Pi | Antigravity | OpenCode |
| --- | --- | --- | --- | --- | --- |
| `harness` key and `launcher.toml` table | `claude` | `codex` | `pi` | `antigravity` | `opencode` (manual launches and dispatch) |
| Home variable | `CLAUDE_CONFIG_DIR` | `CODEX_HOME` | `PI_CODING_AGENT_DIR` | `ANTIGRAVITY_HOME` | `OPENCODE_CONFIG_DIR` |
| Programs required on `PATH` | `claude` | `codex` | `pi` | `agy`, `callboard` | `opencode` |
| Provider name in `levels.toml` / `strengths.toml` | `anthropic` | `openai` | prefix in `model` | `google` | prefix in `model` (`levels.toml` only) |
| `model` format | Claude model name | Codex model name | `provider/model` | Antigravity model name | `provider/model` (no whitespace or `#`) |
| `effort` values | `low`, `medium`, `high`, `xhigh`, `max` (forks/side) | `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`, `ultra` (forks/side) | `off`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max` (forks/side) | `none`, `low`, `medium`, `high`, `xhigh`, `max` (must match model suffix if present) | non-empty without whitespace or `#`; `none` omits `#EFFORT` |
| `HOME` inside the session | account's home | account's home | account's home | `[antigravity].home` | account's home |
| Standing agents (`agent.toml` / `sync`) | yes | yes | yes | yes | no |
| Dispatched spores | yes | yes | yes | yes | yes |
| Fork and side sessions (`slimemold attach`) | yes | yes | yes | no | no |
| Built-in `nono` sandbox | yes | yes | yes | yes | no |
| Custom sandbox `{session_dir}` | yes | no | yes | no | no |
| Self-exit on macOS | `slimemold exit` via `slimemold.claude_host` | `slimemold.exit` tool via `slimemold.codex_host` | `slimemold exit` via `adapters/pi.ts` | `slimemold exit` via `antigravity_exit_hook` | none |
| Login & home sharing | separate `home`; keychain blocked inside `nono` | `~/.codex` for Hooklinesinker hooks | `auth.json` inside `home` | private `0700` `home` | `OPENCODE_CONFIG_DIR` from `home` |
| Hooklinesinker hooks | `--agent claude` with `CLAUDE_CONFIG_DIR` set | `--agent codex` (writes `~/.codex` only) | `--agent pi` with `PI_CODING_AGENT_DIR` set | `ingest --agent antigravity --event SessionStart` (must sort before startup hook) | `--agent opencode` (plugin) |

For `claude`, `codex` and `pi`, `slimemold launch` accepts any non-empty printable `effort` without
a leading `-`; the lists in the table are enforced by Slime Mold on forks and side sessions.

## Claude Code

- **Home:** set `[homes].claude` in `config.toml` and `[claude].home` in `launcher.toml` to the same
  directory (for example `~/first-fleet/claude`). Whenever `[claude]` is in `launcher.toml`, the
  launcher sets `CLAUDE_CONFIG_DIR` for every agent program, including OpenCode; `HOME` stays your
  account's home.
- **Login:** kept separately inside `CLAUDE_CONFIG_DIR`, or supplied via a token (such as
  `CLAUDE_CODE_OAUTH_TOKEN` from `claude setup-token`). Inside the `nono` sandbox, macOS's keychain
  is closed, so a sandboxed spore needs an injected token.
- **Permissions:** controlled by `settings.json` inside `CLAUDE_CONFIG_DIR` (for example
  `defaultMode: "acceptEdits"` and explicit `allow` rules for `bellhop`, `callboard` and
  `slimemold`). `acceptEdits` covers only the agent's working directory; add extra folders to
  `permissions.additionalDirectories` if an agent must edit outside it.
- **Hooks:** install with `CLAUDE_CONFIG_DIR=/path/to/home hooklinesinker hooks install --agent claude`.
  `slimemold.claude_host` adds its own `--settings` overlay for loopback HTTP self-exit hooks, so do
  not pass a second `--settings` argument.
- **Model names and effort:** passed as `--model MODEL --effort EFFORT` with
  `--append-system-prompt-file PROMPT_FILE`. `--name <agent>` is added when the prompt file's stem
  is a valid agent name and does not match `spore-[0-9a-f]{32}`. Both forks and side sessions pass
  `--fallback-model ""`; only forks also pass `--system-prompt-snapshot off`.
- **First start:** run `CLAUDE_CONFIG_DIR=/path/to/home claude` once in the agent's working directory
  to choose a theme, log in, read security notes, and answer the folder-trust prompt (**No** is
  preselected).
- **Self-exit:** run `slimemold exit` as a standalone shell command. `slimemold.claude_host` checks
  the Bellhop binding and loopback hooks before sending `SIGTERM` to its child. Do not pass a second
  `--settings` argument; set other hooks in normal Claude settings. See [Commands](commands.md#exit).
- **What does not work:** `save_login` in `nono` is refused (Claude Code has no single login file).
  Checkout paths that produce a Claude session folder name longer than 200 characters are refused in
  `nono` or with `{session_dir}`. A second `--settings` flag is refused by `slimemold.claude_host`.

## Codex

- **Home:** set `[homes].codex` in `config.toml` and `[codex].home` in `launcher.toml` to the same
  directory. The launcher sets `CODEX_HOME` and keeps `HOME` as your account's home.
- **Login:** ordinary Codex sessions use their usual sign-in. Sandboxed spores use a key for the
  active custom provider or a spore-only file-store sign-in. Only their app-server receives
  injected secrets. See [sign-in for sandboxed Codex spores](secrets.md#sign-in-for-sandboxed-codex-spores).
- **Spore sandbox.** Choose `"nono"` for the spore profile under `[spore_sandbox.profiles]`. The
  app-server and remote terminal share a private `CODEX_HOME` beside the checkout. `nono` confines
  both processes and their tools. See
  [Add a Codex spore](sandboxes-and-private-projects.md#add-a-codex-spore).
- **Permissions:** `claude/settings.json` has no effect on Codex. For Git worktrees, Codex keys
  folder trust to the main clone's `[projects."<clone_root>"]` entry in `CODEX_HOME/config.toml`;
  optional `trusted_clone_roots` under `[codex]` in `launcher.toml` lists parent directories whose
  direct non-symlink Git clone subdirectories get `trust_level = "trusted"` appended before Codex
  starts without overwriting existing entries. The launcher passes
  `--dangerously-bypass-hook-trust` on both the remote terminal (`codex-ui`) and Codex forks/side
  sessions so enabled hooks run without a review screen; vet hooks in `CODEX_HOME` before opting in.
  The launcher trusts a `nono` spore's checkout for its own launch.
- **Hooks:** Hooklinesinker writes Codex hooks to `~/.codex` only, so name `~/.codex` as `home` when
  using it. When running Codex outside the launcher, approve them once under `/hooks`.
- **Model names and effort:** passed as `-c model=<model> -c model_reasoning_effort=<effort>`, with
  the prompt in `-c developer_instructions=<prompt>`. Dispatched spores also receive
  `SLIMEMOLD_CODEX_SPORE_STARTUP=1` on the server leg. Forks and side sessions accept efforts
  `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`, `ultra`.
- **First start:** run Codex once by hand in the working directory to log in, accept prompts, and
  authorize the `slimemold.exit` MCP tool (for example **Always allow**) if you want unattended
  restarts.
- **Self-exit:** call the native no-argument `slimemold.exit` tool, not a shell command.
  `slimemold.codex_host` wraps both the `app-server` and the remote terminal. It is tested with
  `codex-cli 0.172.0`, `codex-cli 0.179.0`, and `codex-cli 0.180.0` and starts any version at or
  above the oldest tested version (`0.172.0`, compared numerically; pre-release or build suffixes
  count as that base version). Versions not in the tested list log one untested-version line in the
  server log and start without an alert; older or unreadable versions are refused. See
  [Codex restart isolation](../codex-restart.md) and [Commands](commands.md#exit).
- **What does not work:** custom sandbox commands accept `{session_dir}` for Claude Code and Pi
  only. Command-line flags take no `--name` for standing agents. `codex-cli` versions older than
  `0.172.0` or unreadable versions fail to start through `slimemold.codex_host`.

## Pi

- **Home:** set `[homes].pi` in `config.toml` and `[pi].home` in `launcher.toml` (for example
  `~/.pi/agent`). The launcher sets `PI_CODING_AGENT_DIR` and keeps `HOME` as your account's home.
- **Login:** stored in `auth.json` inside `PI_CODING_AGENT_DIR`. In the `nono` sandbox, `auth.json`
  is read-only by default; setting `save_login = true` on a `nono` spore profile lets it write
  `auth.json` to save refreshed tokens, which carries the risk that a key starting with `!` is
  executed as a command by your next Pi session outside the sandbox.
- **Permissions:** configured in Pi's own directory (`claude/settings.json` has no effect).
- **Hooks:** set `PI_CODING_AGENT_DIR` to the agent folder when running
  `hooklinesinker hooks install --agent pi`, and install Bellhop's Pi extension there. Slime Mold
  loads its own `adapters/pi.ts` extension automatically with `-e` at launch.
- **Model names and effort:** `model` must be `provider/model` (without it `slimemold sync` refuses
  the agent), and the provider prefix is what you use in `levels.toml` and `strengths.toml`. Effort
  is passed as `--thinking EFFORT`. Forks and side sessions pass `--provider` and `--model`
  separately, plus `--slimemold-exact-model <provider>/<model>` (so Pi exits rather than falling
  back or fuzzy-matching) and `--slimemold-fork-ready <notice>.ready`.
- **First start:** run Pi once by hand with `PI_CODING_AGENT_DIR` set to log in and trust folders.
- **Self-exit:** run `slimemold exit` as a standalone shell command. Slime Mold's `adapters/pi.ts`
  extension verifies the binding twice and calls `ctx.shutdown()`. For dispatched spores it also
  reads `SLIMEMOLD_SPORE_HANDLE` and `SLIMEMOLD_SPORE_SESSION` and joins Callboard automatically on
  the first start of the original session (never after resume, fork or reload). Find the wheel's
  extension with
  `python -c 'from importlib.resources import files; print(files("slimemold") / "adapters/pi.ts")'`.
  When loading a source checkout or copy instead of the wheel's file, set `SLIMEMOLD_PYTHON` to the
  absolute Slime Mold interpreter at Pi startup. See [Commands](commands.md#exit).
- **What does not work:** bare model names without `provider/` are refused. Fork/side initial
  messages cannot begin with `@` (Pi reads `@file` even after `--`).

## Antigravity

- **Home:** set `[homes].antigravity` in `config.toml` and `[antigravity].home` in `launcher.toml`
  to a canonical private (`0700`) directory separate from your account's home. Unlike every other
  agent program, Antigravity runs with `HOME` set to its own `home` (and `ANTIGRAVITY_HOME` is not
  passed to other programs). The launcher adds a symlink named after `fleet_root`'s last folder so
  `~/<name>/...` paths in role text keep working inside `HOME`, and passes `XDG_CONFIG_HOME`,
  `XDG_DATA_HOME` and `XDG_STATE_HOME` resolved from your account's home.
- **Login:** kept inside `[antigravity].home` for ordinary sessions. Sandboxed spores use either
  `AGY_LLM_GATEWAY_URL` with `AGY_LLM_GATEWAY_API_KEY` or a separate `antigravity_auth_dir` (real
  OAuth token renewal was not seen in trials). See
  [sign-in for sandboxed Antigravity spores](secrets.md#sign-in-for-sandboxed-antigravity-spores).
- **Spore sandbox.** Choose `"nono"` for the spore profile under `[spore_sandbox.profiles]`. Each
  spore gets a private mode `0700` home beside its checkout with read-only copies of shared config
  (omitting `agents/`, `projects/` and `slimemold.antigravity_exit_hook` handlers). Conversations
  move into the shared home after verified exit. See
  [Add an Antigravity spore](sandboxes-and-private-projects.md#add-an-antigravity-spore).
- **Permissions and settings:** set `fleet_root` and `hooklinesinker` under `[antigravity]` in
  `launcher.toml`. By default, `.gemini/antigravity-cli/settings.json` must contain
  `"enableTerminalSandbox": true`. Launch fails if a required setting differs or if
  `.gemini/config` or the settings file leaves the home via symlinks. Permanent agents get
  `agy --settings '{"enableTerminalSandbox": false}'` so self-exit can see the process list.
  Spores use their own sandbox policy. If you previously omitted
  `permanent_settings`, set `permanent_settings = {}` under `[antigravity]` to keep the profile's
  sandbox setting. See [launcher.toml](configuration-files.md#launchertoml) for overrides.
- **Hook export:** run `slimemold integration export antigravity` and merge its two named groups
  into `.gemini/config/hooks.json`. With Loadout, save the output as a named hooks fragment and
  include it in the Antigravity profile alongside Hooklinesinker. Managed installs use
  `current/bin/python` so both groups work across version switches. The startup hook then switches
  to the interpreter pinned at launch. A plain virtual environment uses its resolved `bin/python`.
  If you use a custom startup command, set `startup_hook` to that exact command in `launcher.toml`.
- **Hooks:** `.gemini/config/hooks.json` must contain exactly one enabled `SessionStart` command
  for Hooklinesinker ingestion (`<hooklinesinker> ingest --agent antigravity --event SessionStart`)
  and one for `startup_hook` in a group whose name sorts alphabetically **after** the Hooklinesinker
  group. Permanent agents must also register `slimemold.antigravity_exit_hook` for `PreInvocation`,
  `PreToolUse` (matcher `""`, `"*"`, `".*"` or omitted), and `Stop`.
- **Model names and effort:** passed as `agy --model MODEL --effort EFFORT`. If `model` ends with
  `-<level>` where `<level>` is one of `none`, `low`, `medium`, `high`, `xhigh`, `max`, then
  `effort` must match that suffix or launch is refused.
- **First start:** run `agy` with `HOME` pointing at `[antigravity].home` to complete login and
  initial setup before managed launches. Both `agy` and `callboard` must be on the launch `PATH`.
  Permanent agents write their definition to `.gemini/config/agents/<name>.md` and start with
  `agy --agent <name>`.
- **Self-exit:** run `slimemold exit` as a standalone shell command. It writes a 120-second request
  under `$XDG_STATE_HOME/slimemold/antigravity-exit` and `antigravity_exit_hook` sends `SIGTERM`
  after the turn finishes idle. It refuses if Antigravity's terminal sandbox hides the process
  list, so permanent agents need `enableTerminalSandbox = false`. End any running background
  command or subagent first. On
  `clock-nudge`, open permanent Antigravity launch records whose `(pid, started_at)` is gone get
  `ended_at` together with `ended_at_observed: true`, and matching
  `.slimemold-antigravity-permanent-*` startup files are removed without following symlinks.
  Register `slimemold.antigravity_exit_hook` in `.gemini/config/hooks.json` for `PreInvocation`
  (records the `lastUserInput` digest on the post-request model call and cancels on
  `invocationNum == 0` or a changed input digest), `PreToolUse` (cancels if another tool call starts
  after `slimemold exit`), and `Stop` (schedules a brief 1-second check when
  `terminationReason == "NO_TOOL_CALL"` and `fullyIdle` is `true`, then re-verifies the request,
  process, and start time before removing the request and sending `SIGTERM` to that exact `agy`
  process):

  ```json
  "slimemold-exit": {
    "PreInvocation": [
      {
        "type": "command",
        "command": "/path/to/slimemold/current/bin/python -I -m slimemold.antigravity_exit_hook",
        "timeout": 5
      }
    ],
    "PreToolUse": [
      {
        "matcher": ".*",
        "hooks": [
          {
            "type": "command",
            "command": "/path/to/slimemold/current/bin/python -I -m slimemold.antigravity_exit_hook",
            "timeout": 5
          }
        ]
      }
    ],
    "Stop": [
      {
        "type": "command",
        "command": "/path/to/slimemold/current/bin/python -I -m slimemold.antigravity_exit_hook",
        "timeout": 5
      }
    ]
  }
  ```

  See [Commands](commands.md#exit) and [the origin handoff protocol](../origin-handoff.md).
- **What does not work:** forks and side sessions are not supported. Custom sandbox `{session_dir}`
  is refused because Antigravity stores sessions by conversation ID. Because
  `HOME` moves to `[antigravity].home` (or the spore's private home in `nono`), any tool
  configuration it expects in your real home must be named under `[antigravity.env]` (or read via
  absolute paths). Launching two `agy` processes in the same second can overwrite lines in one
  shared log file.

## OpenCode

- **Home:** `[opencode].home` in `launcher.toml` sets `OPENCODE_CONFIG_DIR`. OpenCode's home and
  `[opencode.env]` are passed only when launching OpenCode, never to other agent programs.
  `OPENCODE_CONFIG_DIR` and `OPENCODE_CONFIG_CONTENT` are reserved and cannot be set under
  `[opencode.env]`; you can set `OPENCODE_DB` there to isolate the session database while keeping
  `HOME` and `XDG_*` intact.
- **Login:** handled by your OpenCode configuration inside `OPENCODE_CONFIG_DIR`.
- **Permissions:** left to your OpenCode configuration; Slime Mold passes no permission flags.
- **Hooks** for spores require the Hooklinesinker and Bellhop plugins. See
  [OpenCode spores](spores-and-levels.md#opencode-spores).
- **Model names and effort:** `model` must be `provider/model` (printable, non-empty halves, no
  whitespace, `#`, NUL, or leading `-`). `effort` must be a printable non-empty token without
  whitespace, `#`, NUL, or leading `-`; `none` selects `MODEL` as written, and any other value
  selects `MODEL#EFFORT`. The launcher generates `OPENCODE_CONFIG_CONTENT` with that model and
  `instructions: [PROMPT_FILE]`, and sets `OPENCODE_DISABLE_CLAUDE_CODE=1`,
  `OPENCODE_DISABLE_EXTERNAL_SKILLS=1`, and `OPENCODE_DISABLE_AUTOUPDATE=1` (overriding
  `[opencode.env]`).
- **First start:** start `opencode` standalone through `slimemold launch`:

  ```sh
  slimemold launch --config /path/to/launcher.toml opencode provider/model none /path/to/prompt.md -- "message"
  ```

  An optional `--cwd DIR` before `--` sets the working directory.
- **Self-exit:** none.
- **Dispatch** uses `harness = "opencode"` in `spores/profiles.toml` and the built-in launcher.
  Slime Mold starts each spore in a private tmux session and supports `claim`, `accept`, `drop`,
  `finish`, `close`, `retire`, and failed-start cleanup via guarded quit input into that terminal.
  See [OpenCode spores](spores-and-levels.md#opencode-spores).

## Where to go next

- [Getting started](getting-started.md): set up your first Claude Code agent and spore.
- [Agents](agents.md): define agents and change instructions, model, effort and memory.
- [Secrets](secrets.md): control which environment variables and keys reach each agent program.
- [All guides](README.md): the full list of user guides.
- [The launcher example](../launcher.example.toml), [Launcher internals and wrapper API](../launcher.md),
  [Commands](commands.md#exit), and [Configuration files](configuration-files.md): full key lists
  and internals.
- [Codex restart isolation](../codex-restart.md) and [Origin handoff](../origin-handoff.md):
  protocol details for Codex and Antigravity.
