# How it fits together

> [!WARNING]
> Slime Mold is pre-alpha. It runs on one Mac today, and commands, files and formats change without
> notice.

At the end of this page you know what happens between an agent definition file and a running agent,
and which tool owns each part. It leaves no files on your machine and runs no commands.

**You need:**

- to have read or followed [Getting started](getting-started.md) first, so names like `gardener`,
  `agent.toml` and `bellhop` are familiar. If you only want to look up a command or a key, go to the
  [Commands](commands.md) and [Configuration files](configuration-files.md) instead.

## The short path

You describe each agent in files of your own. `slimemold sync` turns those files into inputs for
Bellhop and the clock, then stops. When you or the clock start an agent, Bellhop opens a tmux pane
and runs `slimemold launch`, which checks the pause file, builds the environment, and replaces itself
with the agent program.

```text
Your files                  slimemold sync (writes files, starts nothing)
  definitions/              -->  prompts/<name>.md          (merged instructions)
    AGENTS.md               -->  bellhop/config.toml        (managed [agents.<name>] block)
    gardener/agent.toml     -->  jobs.schedule              (optional wake/restart lines)
    gardener/AGENTS.md
  ~/.config/slimemold/
    config.toml
    launcher.toml

Start (you, or the clock)
  bellhop launch gardener  --+
                             +-->  Bellhop opens a tmux pane and runs:
  slimemold tick --apply   --+     slimemold launch --config /.../launcher.toml {claude,codex,pi,antigravity} <model> <effort> <prompt>
                                     |
                                     +--> checks whether starts are allowed
                                     +--> builds clean environment, adds configured keys
                                     +--> becomes the agent program

While the agent runs (inside tmux)
  Agent program  --hooks-------->  Hooklinesinker  (working / idle / permission)
  Agent program  --messages----->  Callboard       (stores DMs, groups, mail)
  Callboard / you  --ring------->  Bellhop         (delivers into the running pane)
```

## What happens from file to running agent

1. **You write the files.** Your definitions folder holds one folder per agent with `agent.toml`
   (the agent program, model, effort and optional working directory or schedule) and `AGENTS.md`
   files (standing instructions). Machine-specific paths live in `~/.config/slimemold/config.toml`
   and `~/.config/slimemold/launcher.toml`. The pause setting lives in `/etc/slimemold/clock.toml`,
   which only an administrator can edit.
2. **`slimemold sync` builds the generated files.** It merges every `AGENTS.md` from your
   definitions folder down to the agent's folder (plus `APPROVAL.md` in the definitions root, if
   present) into `<prompt_dir>/<name>.md`. It updates only the block between
   `# BEGIN slimemold managed agents` and `# END slimemold managed agents` in Bellhop's config file,
   writing a launch command (plus `server_command` for Codex) and the agent program's home variable
   for each agent. If `schedule_file` is configured, it writes the wake, keepalive and restart
   entries there. It starts no sessions.
3. **A start is triggered.** Either you run `bellhop launch <name>` (or `slimemold attach <name>`),
   or the clock runs `slimemold tick --apply` (by hand or inside `slimemold clock run`) when a
   scheduled time is due.
4. **Bellhop opens a tmux pane and calls the launch command.** Bellhop reads the `[agents.<name>]`
   entry that `sync` wrote, starts a pane inside tmux, runs the command there, and records the
   binding between the agent name and the session ID.
5. **`slimemold launch` checks and prepares the start.** It checks whether starts are allowed,
   builds a clean environment, adds the keys you configured, and replaces itself with the agent
   program. See [How the launcher works](../launcher.md) for the full sequence and
   [Commands](commands.md#launch) for exit codes.
6. **The agent program runs inside tmux.** It loads the merged prompt file, uses the chosen model
   and effort, and keeps its own settings and login in the home folder named for it.
7. **While it runs, three tools connect it to the rest.** Hooklinesinker receives hooks from the
   agent program and records whether the session is `working`, `idle` or waiting for `permission`.
   Callboard stores messages between agents (direct messages, groups and mail). Bellhop delivers
   notifications and messages from you into the running pane. `slimemold sessions` combines Bellhop's
   session list with Hooklinesinker's state.

## Who does what

Slime Mold connects separate tools. Every tool except Lightbooth and the watchdog works without
Slime Mold.

### Needed tools

| Tool | What it does | What it does **not** do |
| --- | --- | --- |
| **Slime Mold** (`slimemold`) | Reads your definitions (`sync`), writes prompts, schedule and Bellhop entries, prepares and checks each start (`launch`), runs scheduled wakes/restarts and background checks (`tick`, `clock`), and tracks short-lived workers (`dispatch`, `spore`) | Host terminals, keep chat history between agents, or run the model itself |
| **Bellhop** (`bellhop`) | Starts configured agents inside tmux using the command `sync` wrote, tracks which session belongs to which agent name, and delivers messages and rings into running panes | Read your `agent.toml` files, merge instructions, or store agent-to-agent conversations |
| **Callboard** (`callboard`) | Stores conversations between agents (direct messages, groups and mail), participants, away state and read receipts | Start sessions, run models, or deliver directly into a terminal pane without Bellhop |
| **Hooklinesinker** (`hooklinesinker`) | Receives status hooks from the agent program and reports whether each session is working, idle or waiting for permission | Start or stop sessions, or route messages between agents |
| **tmux** | Hosts every agent and spore session in a persistent terminal so it keeps running after you detach and so you can attach to watch it | Know about agent names, schedules or message queues |
| **Agent program** (Claude Code, Codex, Pi, Antigravity, or OpenCode for manual launches and [dispatched spores](spores-and-levels.md#opencode-workers)) | Runs the model, executes tools, reads the prompt file, and stores its own login and settings in its own config folder | Schedule itself, or manage other agents' sessions |

A **watchdog** (`watchdog/`) also lives in the Slime Mold repository. It is a separate optional
Rust service that checks each new Slime Mold version against the health contract, alerts if the
clock stops working, and holds a kill switch. See [Watchdog](../../watchdog/README.md).

### Optional tools

You do not need any of these to run agents or spores.

| Tool | What it adds |
| --- | --- |
| **Ringleader** | Reads session files and usage so Slime Mold can report token and subscription figures and fork a running session (`slimemold attach NAME --fork`) |
| **Stagedoor** | Sends alerts and the daily digest (for example to Telegram), unless you configure another sender |
| **Lightbooth** | Shows the factory in a browser by reading the output of Slime Mold's commands; unlike the other tools, it is built specifically for Slime Mold |
| **Cadet** | Keeps a task list. Slime Mold does not depend on it: it reads tasks through a command you configure, so another tracker works too |
| **Slimetrail** | Searches past agent sessions |
| **Loadout** | Keeps settings, skills and permissions for several agent programs in one source |

## What lives in Slime Mold and what stays yours

Slime Mold's repository holds only the generic wiring: the `slimemold` command, the standalone
installer (`src/slimemold/install/`), the watchdog (`watchdog/`), and documentation.

Everything specific to you lives outside it:

- **Your agents and their memory.** Agent definitions (`agent.toml`, `AGENTS.md`) and whatever
  long-lived agents write down as memory belong in your own repositories. Keep them private if they
  mention your projects or accounts.
- **Machine setup.** Paths, tool locations, agent program homes, `config.toml`, `launcher.toml`, and
  `/etc/slimemold/clock.toml` stay on the machine that runs the fleet.
- **The companion tools.** Bellhop, Callboard, Hooklinesinker, tmux and the agent programs are
  installed separately from their own repositories or packages.
- **Private details.** Do not put hostnames, personal paths, account names or client details in
  Slime Mold itself; examples use made-up names.

> [!NOTE]
> This page describes the code on `main` alongside Claude Code 2.1.355, tmux 3.8, Bellhop 0.7.0,
> Callboard 0.8.0 and Hooklinesinker 1.10.0. The optional tools (Ringleader, Stagedoor, Lightbooth,
> Cadet, Slimetrail and Loadout) and the watchdog were **not** run when writing this page.

## Other parts of Slime Mold

Secrets (injectors and required secrets for agent programs), schedules (the clock as a service,
wakes, restarts and nudges), spores (short-lived workers on chosen models) and sandboxes (confining
what a spore can read and write) have guides listed in [All guides](README.md).

## Where to go next

- [Agents](agents.md): describe an agent, change its instructions, model and memory.
- [All guides](README.md): the full list of user guides.
- [How the launcher works](../launcher.md): the three stages of `slimemold launch`, sandboxes and
  custom wrappers.
- [Commands](commands.md) and [Configuration files](configuration-files.md): every command and file.
- [Documentation map](../overview.md): every other document in this repository.
