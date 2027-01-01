# Agents

> [!WARNING]
> Slime Mold is pre-alpha. It runs on one Mac today, and commands, files and formats change without
> notice. Follow this page to try it out, not to depend on it.

At the end of this page your `gardener` agent from [Getting started](getting-started.md) has updated
instructions, a memory file it reads and adds to across restarts, and a changed model and effort. You
also know how to add another agent and remove one. The changes stay in `~/first-fleet` and the
managed block of `~/.config/bellhop/config.toml` until you undo them or run step 10 of Getting
started.

**You need:**

- the setup from steps 1 to 7 of [Getting started](getting-started.md), with `~/first-fleet` in
  place, `slimemold` on your `PATH`, and `gardener` running;
- enough room on your Claude subscription for a few turns on `haiku` and one or two on `sonnet`.
  If `~/.config/slimemold` belongs to a fleet you depend on rather than the Getting started example,
  do not paste these commands there: they edit `~/first-fleet` and overwrite `gardener`'s entries.

## What describes an agent

A folder inside `agents_dir` that contains an `agent.toml` file defines one agent. The folder's
name is the agent's name: lowercase letters, digits, `-` and `_`, starting with a letter or digit,
up to 64 characters. Names must be unique across `agents_dir`, even inside subfolders.

These keys in `agent.toml` describe a single agent:

| Key | Needed | What it sets |
| --- | --- | --- |
| `harness` | yes | The agent program: `claude`, `codex`, `pi` or `antigravity` |
| `model` | yes | The model name (for `pi`, write `provider/model`) |
| `effort` | yes | The reasoning effort value passed to the agent program |
| `cwd` | no | The folder the agent starts in (otherwise `default_cwd` from `config.toml`) |

`agent.toml` also accepts `wake`, `wake_days`, `keepalive`, `restart`, `restart_only_idle`,
`strength` and `managed_start` (off by default; see [Managed start](#managed-start)) for
scheduling, provider outages and starting sessions. Unknown keys stop `slimemold sync`.

> [!NOTE]
> This page was tried on macOS with Claude Code 2.1.355, tmux 3.8, Bellhop 0.7.0, Callboard 0.8.0
> and Hooklinesinker 1.10.0. These parts were **not** run:
>
> - changing `harness` to Codex, Pi or Antigravity (and `wrapper_dir`, `program`, `APPROVAL.md`
>   and nested subfolder `AGENTS.md` layers);
> - `slimemold restart NAME --apply` (which requires a configured recipient list);
> - changing `cwd` to a different directory that still needs first-start trust.

## End it and start it again

A running session keeps the instructions, model and effort it started with. After you edit
`definitions/` and run `slimemold sync`, end `gardener` and start it again:

```sh
bellhop send gardener 'Run `slimemold exit` as a command of its own, then end your turn.' --from me
```

`slimemold exit` asks Slime Mold to shut down the session cleanly. Wait until `bellhop agents` shows
`failed` and `slimemold sessions` shows `not running`, in that order (`failed` only means the
session has ended; until Bellhop has looked, `slimemold sessions` can show `unknown`). Then start
`gardener` again:

```sh
bellhop launch gardener --start-prompt "Start as your instructions say."
```

When `managed_start = true` is set for `gardener`, run `slimemold start gardener` instead (Bellhop
refuses `bellhop launch` with `wake_command_configured`).

If an agent refuses to run `slimemold exit`, attach with `slimemold attach gardener`, type `/exit`
and press Enter, then wait for `bellhop agents` to show `failed`.

With the clock policy and recipient list configured, `slimemold restart NAME --apply` (run from your
terminal outside any bound agent session) does both steps at once. See
[Day-to-day operation](day-to-day-operation.md#6-restart-one-agent) and
[Commands](commands.md#restart).

## 1. Change the instructions

An agent's prompt is built from every `AGENTS.md` file along the path from `agents_dir` down to the
agent's own folder, in order. For `gardener`, that is:

1. `~/first-fleet/definitions/AGENTS.md`
2. `~/first-fleet/definitions/gardener/AGENTS.md`

If you place agents in a subfolder such as `definitions/garden/gardener/`, then
`definitions/garden/AGENTS.md` is added between them. If `agents_dir` itself contains a regular
file named `APPROVAL.md`, `sync` inserts it directly after `definitions/AGENTS.md` for every agent
and spore. A file with that name anywhere else is ignored.

Add a short rule to `gardener`'s own instructions:

```sh
cat <<'EOF' >> ~/first-fleet/definitions/gardener/AGENTS.md

End every reply to `me` with the word `Done.` on its own line.
EOF
```

Run `slimemold sync` and check the assembled prompt file:

```sh
slimemold sync
tail -n 3 ~/first-fleet/prompts/gardener.md
```

```text
If one of these steps fails, say what failed and stop.

End every reply to `me` with the word `Done.` on its own line.
```

`sync` rewrote `~/first-fleet/prompts/gardener.md`, which starts each layer with a heading such as
`# gardener/AGENTS.md`. End `gardener` and start it again, then ask it a question and watch its
reply in `slimemold attach gardener` (leave with `Ctrl-B`, then `D`):

```sh
bellhop send gardener "Which file in your folder lists plants?" --from me
```

Its reply names `plants.csv` and ends with `Done.` on its own line.

**If the reply does not follow the new rule,** check that `tail -n 3 ~/first-fleet/prompts/gardener.md`
contains the line, and that you ended and started `gardener` after `slimemold sync`.

## 2. Give it a memory

Slime Mold has no built-in memory store and no `memory` key in `agent.toml`. A long-lived agent's
memory is plain files that you tell it to read and update in its `AGENTS.md`.

Create a memory folder inside `~/first-fleet/work` (so Claude Code's `acceptEdits` setting already
covers it) with a starting file:

```sh
mkdir -p ~/first-fleet/work/memory
cat <<'EOF' > ~/first-fleet/work/memory/gardener.md
Last year's frost arrived on April 10.
EOF
```

Write the absolute path into `AGENTS.md`, because `slimemold launch` sets `HOME` to the account's
home (except Antigravity, which uses its own `home`):

```sh
MEMORY_FILE="$(cd ~/first-fleet/work/memory && pwd -P)/gardener.md"
cat <<EOF >> ~/first-fleet/definitions/gardener/AGENTS.md

Your memory file is \`$MEMORY_FILE\`.
When you start, read it. When \`me\` asks you to remember something, add it as one line to that file.
EOF
slimemold sync
```

End `gardener` and start it again. Ask it to use its memory and save a new note:

```sh
bellhop send gardener "What is in your memory file, and also remember that I prefer bush beans over climbing beans." --from me
```

Once `slimemold sessions` shows `idle`, check the file:

```sh
cat ~/first-fleet/work/memory/gardener.md
```

```text
Last year's frost arrived on April 10.
Prefers bush beans over climbing beans.
```

The agent may phrase the new line slightly differently. End `gardener` and start it again, then ask
what it remembers:

```sh
bellhop send gardener "What do you remember from your memory file?" --from me
```

Attach with `slimemold attach gardener`: it names both April 10 and bush beans.

Because memory is an ordinary file, you can also open it and edit or delete lines yourself, then
restart the agent or ask it to read the file again. If you keep memory outside the agent's working
folder, add that folder to `permissions.additionalDirectories` in `~/first-fleet/claude/settings.json`
(keeping Hooklinesinker's hooks intact) so Claude Code can read and edit it without asking.

**If `gardener` did not write the file,** attach to it to see what happened, and check that the path
in `~/first-fleet/definitions/gardener/AGENTS.md` is absolute and points inside `~/first-fleet/work`.

## 3. Change the model and effort

`~/first-fleet/definitions/gardener/agent.toml` currently contains:

```toml
harness = "claude"
model = "haiku"
effort = "low"
wake = "09:00"
```

Change `model` to `sonnet` and `effort` to `medium`, then run `slimemold sync`:

```sh
sed -i '' -e 's/^model = .*/model = "sonnet"/' -e 's/^effort = .*/effort = "medium"/' ~/first-fleet/definitions/gardener/agent.toml
slimemold sync
grep -A 4 '^\[agents\.gardener\]' ~/.config/bellhop/config.toml
```

```text
[agents.gardener]
harness = "claude"
cwd = "/Users/you/first-fleet/work"
command = ["/Users/you/first-fleet/prefix/bin/slimemold", "launch", "--config", "/Users/you/.config/slimemold/launcher.toml", "claude", "sonnet", "medium", "/Users/you/first-fleet/prompts/gardener.md"]
env = { CLAUDE_CONFIG_DIR = "/Users/you/first-fleet/claude" }
```

Your own output shows your home folder and whichever installed `slimemold` path `sync` chose. End
`gardener` and start it again, then attach with `slimemold attach gardener`: the banner at the top
shows the new model and effort (for example `Sonnet 5.6 with medium effort`).

**If `gardener` fails to start after changing the model,** run `bellhop agents` to see `failed` and
check that the model name and effort value are valid for your agent program and subscription. For
`pi`, `model` must include a provider prefix such as `provider/model` or `slimemold sync` refuses it.

To use a different working directory than `default_cwd`, add `cwd = "/absolute/path"` to
`agent.toml` and run `slimemold sync`. Create the directory first (`sync` does not create it), and
run the agent program there once by hand if it asks to trust new folders (as in step 5 of
[Getting started](getting-started.md)).

To switch an agent to another agent program (`harness`), you also need a matching key under
`[homes]` in `config.toml`, a matching table in `launcher.toml`, Hooklinesinker hooks, a login and
permission settings for that program. See
[With another agent program](getting-started.md#with-another-agent-program) and [All guides](README.md).

## 4. Add or remove an agent

To **add** another agent, create a new folder under `~/first-fleet/definitions/` with its own
`agent.toml` and `AGENTS.md`, then run `slimemold sync`:

```sh
mkdir ~/first-fleet/definitions/seed-clerk
cat <<'EOF' > ~/first-fleet/definitions/seed-clerk/agent.toml
harness = "claude"
model = "haiku"
effort = "low"
EOF
cat <<'EOF' > ~/first-fleet/definitions/seed-clerk/AGENTS.md
You are `seed-clerk`. When you start, run `callboard join seed-clerk`.
EOF
slimemold sync
```

```text
Synced 2 agents: gardener, seed-clerk
```

To **remove** an agent, first end its session if it is running, then delete its definition folder and
run `slimemold sync`:

```sh
rm -r ~/first-fleet/definitions/seed-clerk
slimemold sync
```

```text
Synced 1 agents: gardener
Moved prompt files of gone agents to /Users/you/first-fleet/prompts/gone: /Users/you/first-fleet/prompts/seed-clerk.md
```

`sync` removes `seed-clerk` from Bellhop's config and the schedule file, and moves
`~/first-fleet/prompts/seed-clerk.md` to `~/first-fleet/prompts/gone/seed-clerk-<UTC time>/seed-clerk.md`
(for example `seed-clerk-20261231T175754/seed-clerk.md`). Putting the definition folder back and
running `slimemold sync` creates a fresh `~/first-fleet/prompts/seed-clerk.md` and leaves the moved
copy in `gone/`. Delete that folder under `gone/` (and any memory file of its own) by hand if you no
longer want it.

If you want `gardener` back as it was after Getting started, change `model` back to `"haiku"` and
`effort` back to `"low"`, remove the extra lines from `definitions/gardener/AGENTS.md`, delete
`~/first-fleet/work/memory` and `~/first-fleet/prompts/gone`, run `slimemold sync`, and
restart `gardener`.

## The files behind it

Two configuration files connect your definitions to this machine. For one agent, these keys matter:

- **`~/.config/slimemold/config.toml`**: `agents_dir` (folder with your agent folders), `prompt_dir`
  (assembled prompt files), `bellhop_config` (Bellhop's config file), `default_cwd` (default working
  directory), `launcher_file` (path to `launcher.toml`), and `[homes]` (one folder per agent
  program). Optional `program` pins which installed `slimemold` executable goes into Bellhop's
  entries; optional `wrapper_dir` points at custom `fleet-<harness>` wrappers instead of
  `slimemold launch`. The config needs at least one of `launcher_file` or `wrapper_dir`.
- **`~/.config/slimemold/launcher.toml`**: `path_first` and `path_last` (folders placed before and
  after absolute entries of the caller's `PATH`), `pass` (extra caller variables to forward), `[env]`
  (fixed variables for every agent program), `hold_log` (where held starts are logged; default
  `launch-holds.log` in `$XDG_STATE_HOME/slimemold`, or `~/.local/state/slimemold`), and one table
  per agent program such as `[claude]` with `home` (and optional `env`).

`slimemold sync` replaces each agent's prompt file in `prompt_dir`, the block between
`# BEGIN slimemold managed agents` and `# END slimemold managed agents` in `bellhop_config`, and
`schedule_file` if set. It leaves the rest of `bellhop_config` alone and starts nothing. It refuses
symlinks in its output paths, colliding output paths (including paths matching after Unicode NFD
normalization and case folding; different mounts or macOS firmlinks may not be recognized as
aliases), and (when `wrapper_dir` is not set) any `slimemold` that cannot launch agents (such as a
checkout's `.venv`, a wrapper script, or an older release lacking `launch`; symlinks in the chosen
path stay so deploys move through them).

For a permanent Antigravity agent, the launcher writes `.gemini/config/agents/<name>.md` with
`tools: [read_file, edit_file, write_file, run_command, search_web, schedule, send_message, manage_task, generate_image, define_subagent, invoke_subagent, manage_subagents]`
(an unknown tool name such as `swarm` hangs startup).

When installing clock rules with `--rules-commit`, `sync` prints one status line per file
(`installed, new`, `installed`, `unchanged`, `kept (absent from commit)`, or
`forgotten (removed by hand, absent from commit)`). See
[How `rules/` and `.slimemold-rules/` work](configuration-files.md#how-rules-and-slimemold-rules-work)
for generation switching and `accept_merges.revision`.

When Bellhop starts the agent, it runs `slimemold launch`. If a start fails, the exit code tells you
where it stopped: `75` means starts are paused, `69` means the policy, installed runtime or launcher
file cannot be used (both print the reason on standard error and log a line in `hold_log`, or in the
default hold log if `launcher.toml` was not read yet or cannot be used), and `1` prints the reason
on standard error (for example a missing home folder or an agent program not on `PATH`).

See the [launcher example](../launcher.example.toml) for every key of `launcher.toml`.

## Managed start

Set `managed_start = true` in an agent's `agent.toml` when you want `slimemold start` to own every
start of that agent (the clock, `attach`, `restart`, cycles, provider return, resource wakes, and
waiting messages from Bellhop). It is **off by default**; with nothing configured, `slimemold sync`
writes the exact same Bellhop configuration as before and never probes Bellhop.

`managed_start` requires `launcher_file` without `wrapper_dir`, and `bellhop_config` must match
the Bellhop instance in the same config home (both `sync` and `start` check it before writing).

### What `slimemold start` does

- **One start at a time.** A per-agent lock (`starts/<agent>.lock` under the clock state directory)
  covers the policy check, announcement and opening. A record (`starts/<agent>.json`) outlives the
  lock so a crash is settled before another session opens.
- **Reads Bellhop's rendered entry.** New starts read harness, model, effort, prompt, and `cwd`
  (expanding `~/`) from Bellhop's managed entry and recheck it under the start lock before opening
  or queuing a sandbox request. Missing, drifted, or out-of-sync entries (including a `--wake` call
  whose definition is gone before `sync`) answer `deferred` so waiting messages are not dropped.
  For those deferred replies, direct `slimemold start --json` includes `reason` and `message` (for
  example `"run slimemold sync"`), while `--wake` returns only `schema_version`, `outcome`,
  `request_id`, and `retry_at` (`started` carries `attempt_id` and `deadline`; `already_running`
  carries `session_id`). Finishing and settling an existing start use the record instead.
- **Exact binding and public bootstrap.** `slimemold start` announces the attempt to Bellhop before
  opening the terminal and confirms that exact binding. For Codex and Antigravity, the first text
  holds only the attempt marker and a short public phrase (never a queued message or secret),
  because the process list shows it.
- **Isolated environment.** Spawned sessions receive only Slime Mold's configured environment, never
  caller variables. If your shell points `XDG_STATE_HOME` elsewhere than the configuration's state
  directory, `slimemold tick --apply` and routed managed starts refuse before opening or writing a
  lock or record (`state_home_mismatch`).
- **Sandboxed callers.** Any `slimemold start` call inside a sandbox stores a queued request under
  `starts/.requests/<agent>.json` (never overwriting `starts/<agent>.json`) and returns `deferred`;
  the clock tick expires old requests first, then fulfills up to 4 active attempts per tick within a
  shared 30 s budget (reserving room when settlements are also running; held requests rotate without
  counting against the 4). When a sandboxed worker messages a stopped managed agent, Bellhop's wake
  call queues the start for the clock. Bellhop keeps the message pending until the agent starts.

`slimemold start --json` returns fixed outcomes (`--wake` always exits `0` and speaks Bellhop's v1
JSON protocol):

| Outcome | Meaning | Direct exit code |
| --- | --- | --- |
| `started` | Announced and terminal opened; binding finishes in the background (with `--wait`, waits until bound and returns `started` with `session_id`). | 0 |
| `already_running` | Bellhop already has a live binding for the agent. | 0 |
| `deferred` | Held or busy now (pause, outage, active start, sandboxed request, drift, passing error); includes `reason` and `retry_at` (capped at 15 minutes). | 75 |
| `failed` | Permanent refusal or confirmed failure; includes `reason` and `message`. | 1 |

Exit code `2` is only for command-line usage errors.

### Switching it on

1. Install a Bellhop build with `wake_command`, `bellhop start` and `bellhop codex-start`. Bellhop's
   version string alone does not identify this ability, so `slimemold sync` probes `bellhop` itself
   when switching an agent on.
2. Install a Slime Mold build with `slimemold start`.
3. Add `managed_start = true` to the agent's `agent.toml` and run `slimemold sync`.

While `managed_start = true`, `sync` writes `wake_command`, keeps `command` (and `server_command`
for Codex) whenever an engine is usable so `bellhop codex-start` still works, and omits
`unavailable`. During a provider outage with no fallback engine, `sync` omits `command` and
`server_command` while keeping `wake_command` and still omitting `unavailable`. Re-syncing while
already on does not probe Bellhop again.

### Rolling back

An older Bellhop refuses its entire configuration if `wake_command` is present, so take
`wake_command` out before rolling Bellhop back:

1. Wait until no start is running and switch off while no message waits (`bellhop agents`): a
   Bellhop wake that is `invoking` or `deferred` is not visible to Slime Mold and fails with
   `config_changed` if `wake_command` is removed.
2. Set `managed_start = false` (or remove the key) in `agent.toml` and run `slimemold sync` with
   the newer build. `sync` settles any active record, holds the agent's start lock while writing
   Bellhop's `config.toml`, refuses the whole `sync` if anything blocks, and does not probe Bellhop.
3. Confirm `wake_command` is gone from Bellhop's `config.toml`, then roll back Bellhop or Slime Mold.
   An older Slime Mold build ignores any leftover files in `starts/.requests/` after a rollback.

If `program` is downgraded while an agent still has `managed_start = true`, `sync` and
`slimemold provider out` refuse and tell you to set `managed_start = false` and sync with the newer
build first. If a `sync` was interrupted so `provider-out.sides.json` and Bellhop's `config.toml`
disagree on `wake_command`, `slimemold provider back` and the clock's automatic outage return refuse
and tell you to run `slimemold sync`.

### Health warnings

`slimemold health --json` inspects `starts/`, `starts/.requests/`, and recent `managed-start`
events read-only. It warns about unreadable records or requests, active records or requests stuck
past their deadline, `terminal_stop_unverified`, `binding_unclear`, and a symlinked or non-private
`starts/` or `starts/.requests/` folder, naming the file path and next step.

For `binding_unclear`, run `bellhop agents`, `bellhop sessions`, and `slimemold sessions` to confirm
whether a live session already belongs to the agent before retrying `slimemold start <agent>`.
History-only warnings clear after the next managed start or settlement event for that agent (or
after 24 hours).

## Where to go next

- [How it fits together](how-it-fits-together.md): which tool handles definitions, starts, state
  and messages.
- [Secrets](secrets.md): give agents the keys and tokens they need, and only those.
- [All guides](README.md): schedules, spores, sandboxes and the rest of the user guides.
- [Commands](commands.md#sync) and [Configuration files](configuration-files.md): complete key
  lists, rule sync rules and options.
- [Getting started](getting-started.md#10-take-everything-away): remove everything from `~/first-fleet`.
