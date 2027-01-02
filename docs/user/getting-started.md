# Getting started

> [!WARNING]
> Slime Mold is pre-alpha. It runs on one Mac today, and commands, files and formats change without
> notice. Follow this page to try it out, not to depend on it.

At the end of this page a permanent agent runs on your Mac. You send it a message, it hands a small
task to a spore, checks the answer and ends the spore. The last step removes what this
page has set up; the tools you install in step 1 stay.

- **The agent** is called `gardener`. It is a Claude Code session with a name and standing
  instructions, and the clock can start it at a fixed time.
- **The spore** is a session that gets one task with a written brief, reports the result
  and ends.
- **The task** is a question about a small file, `plants.csv`. You need no repository of your own.

All files are in [`examples/first-fleet`](../../examples/first-fleet) and are also packaged with
Slime Mold so `slimemold init` can set them up from any installation. Both agents use
Claude's smallest model, and every message to them uses a little of your Claude subscription.

## Guided setup with `slimemold init`

Once the tools in step 1 and Slime Mold in step 2 are installed, you can run:

```sh
slimemold init
```

Choose `minimal` (or pass `--preset minimal`). `init` checks prerequisites, copies the
`first-fleet` definitions and `work/plants.csv` without overwriting existing user files, checks
the administrator `/etc/slimemold/clock.toml` start policy, runs `slimemold sync`, and prints the
manual steps that stay under your control (reviewing `claude/settings.json`, installing
Hooklinesinker hooks, and Claude's interactive first-start login/trust) before launching `gardener`.
After completing those steps, confirm at the prompt or re-run `slimemold init --preset minimal --prepared`
to launch `gardener`. To safely undo only what `init` created—preserving edited or unrelated files,
credentials, and shared settings—stop `gardener` and run `slimemold init --undo`.

The numbered steps below show every step in detail if you prefer to run them by hand.

**You need:**

- a Mac with [Homebrew](https://brew.sh), and an account that may use `sudo` for one file in step 3;
- a Claude subscription or an Anthropic Console account, to log in with in step 5;
- no Slime Mold on this Mac yet. If `~/.config/slimemold`, `~/.local/state/slimemold` or
  `/etc/slimemold` exists, do not follow this page: step 3 would overwrite your settings, and step 10
  would delete them.

## 1. Install the tools

| Tool | What it does here | Install |
| --- | --- | --- |
| [Claude Code](https://code.claude.com/docs/en/setup) | the agent program | see its page |
| Python 3.13 or newer, and Git | run and install Slime Mold | `brew install python git` |
| [tmux](https://github.com/tmux/tmux/wiki) 3.2 or newer | the terminal in which agents run | `brew install tmux` |
| [Bellhop](https://github.com/nielsmadan/bellhop) | starts agents and delivers messages to them | `brew install nielsmadan/tap/bellhop` |
| [Callboard](https://github.com/nielsmadan/callboard) | where agents write to each other | `brew install nielsmadan/tap/callboard` |
| [Hooklinesinker](https://github.com/nielsmadan/hooklinesinker) | reports whether a session works or is idle | see below |

Install Bellhop before Callboard. Hooklinesinker is a single file. Download it, compare it with the
published checksum, and put it into `~/.local/bin`:

```sh
cd "$(mktemp -d)"
curl -fLO https://github.com/nielsmadan/hooklinesinker/releases/latest/download/hooklinesinker-macos-universal
curl -fLO https://github.com/nielsmadan/hooklinesinker/releases/latest/download/SHA256SUMS
shasum -a 256 --ignore-missing -c SHA256SUMS &&
  mkdir -p ~/.local/bin &&
  install -m 755 hooklinesinker-macos-universal ~/.local/bin/hooklinesinker
```

Then check that your shell finds all of them. If it does not find Hooklinesinker, add
`~/.local/bin` to your `PATH`.

```sh
claude --version && tmux -V && bellhop --version && callboard --version && hooklinesinker --version
```

> [!NOTE]
> This page was tried from step 2 to step 10 with Claude Code 2.1.355, tmux 3.8, Bellhop 0.7.0,
> Callboard 0.8.0 and Hooklinesinker 1.10.0. These parts of it were **not** run:
>
> - the `brew install` lines and the installation of Claude Code, because both were there already;
> - the `sudo` commands in steps 3 and 10. The content of the file and the answer of
>   `slimemold policy start-check` were checked;
> - the login in step 5, which a token replaced, and `claude auth logout` in step 10;
> - the clock as a service, and every agent program other than Claude Code.

## 2. Install Slime Mold

Everything of this page goes into one folder, `~/first-fleet`:

```sh
mkdir ~/first-fleet
git clone https://github.com/nielsmadan/slimemold.git ~/first-fleet/src
python3 -I -B ~/first-fleet/src/src/slimemold/install --prefix ~/first-fleet/prefix install --main
export PATH="$HOME/first-fleet/prefix/bin:$PATH"
slimemold --version
```

This installs the current state of `main`, because release 0.6.2 has no `slimemold launch`, which
this page needs. The `export` line counts for this terminal only: repeat it in each new one.
[Updating and rolling back](updating-and-rolling-back.md) has the details.

## 3. Allow agents to start

Before each start Slime Mold asks a file that only an administrator can change whether starts are
allowed. Without that file nothing starts. Create it:

```sh
sudo mkdir -p /etc/slimemold
echo 'pause_marker = "/etc/slimemold/paused"' | sudo tee /etc/slimemold/clock.toml
sudo chmod 755 /etc/slimemold
sudo chmod 644 /etc/slimemold/clock.toml
slimemold policy start-check
```

The last command answers with `"decision": "allowed"`. From now on `sudo touch
/etc/slimemold/paused` stops new starts, and removing that file allows them again.

## 4. Copy the example

```sh
cp -R ~/first-fleet/src/examples/first-fleet/{claude,definitions,work} ~/first-fleet/
mkdir -p ~/.config/slimemold
cp -n ~/first-fleet/src/examples/first-fleet/config/*.toml ~/.config/slimemold/
```

Your folder now holds:

```text
~/first-fleet/
  src/            Slime Mold's source, with the example
  prefix/         the installed Slime Mold
  claude/         Claude Code's settings for your agents, apart from your own
  definitions/    who your agents are
  work/           the folder they work in
```

**`~/.config/slimemold/config.toml`** tells Slime Mold where things are:

```toml
agents_dir = "~/first-fleet/definitions"
prompt_dir = "~/first-fleet/prompts"
launcher_file = "~/.config/slimemold/launcher.toml"
bellhop_config = "~/.config/bellhop/config.toml"
schedule_file = "~/first-fleet/jobs.schedule"
default_cwd = "~/first-fleet/work"

[homes]
claude = "~/first-fleet/claude"
```

**`~/.config/slimemold/launcher.toml`** says how a session is started: the folders to search for
programs first, and the Claude Code settings to use.

```toml
path_first = ["~/first-fleet/prefix/bin", "~/.local/bin", "/opt/homebrew/bin"]

[claude]
home = "~/first-fleet/claude"
```

**`definitions/`** holds the agents. A folder with an `agent.toml` is one agent, named after the
folder. This is `definitions/gardener/agent.toml`:

```toml
harness = "claude"
model = "haiku"
effort = "low"
wake = "09:00"
```

`harness` names the agent program. `wake` is the time of day at which the clock starts the agent if
it is not running.

An agent's instructions are the `AGENTS.md` files from `definitions/` down to its own folder.
`definitions/AGENTS.md` is for everybody:

```markdown
You are part of a small fleet of coding agents on one Mac. Nobody answers questions in your
terminal, so never wait there.

Run one command at a time, without `;`, `&&` or a pipe. A combined command can stop at a question
that nobody answers.

Agents write to each other on Callboard. `callboard dm NAME "TEXT"` sends a message.
`callboard inbox` shows who wrote to you, and `callboard read @NAME` what NAME wrote.

A message `from me` comes from the person who runs the fleet. They read in your terminal what
you answer; you cannot write to them on Callboard. When `me` asks you to end your session, run
`slimemold exit` as a command of its own.
```

`definitions/gardener/AGENTS.md` is for the gardener alone. Most of it says how to give work to a
spore. Four names occur in it: the *task key* is a name you choose for the task. The *finding ID* is
a name for the question it answers. The *attempt ID* is the number of the spore that works on it. A
*receipt* is a number that proves that a step was recorded.

```markdown
You are `gardener`. You look after the project `garden` in your working directory.

When you start, run `callboard join gardener`.

You give work to a spore, a short-lived session with one task:

1. Write the task to `brief.md`: what to find out, and the finding ID to report it under.
2. `slimemold dispatch --project garden --task TASK --level low --brief brief.md` prints a receipt.
3. `slimemold spore start --wait RECEIPT` starts the spore and prints its attempt ID.
4. End your turn. The spore writes to you on Callboard when it has a result. If it only says what it
   is going to do, end your turn again and wait.
5. Check the result yourself. If it is wrong, tell the spore what is wrong. If it is right, run
   `slimemold spore accept ATTEMPT --diagnosed ID 'RESULT' 'SOURCE'`. RESULT is the answer in a few
   words, SOURCE is where you checked it.
6. The spore must now run `slimemold spore finish --diagnosed ID 'RESULT' --summary 'Done.'` with the
   same RESULT, character for character. Send it that whole command on Callboard; do not run it
   yourself. End your turn.
7. When the spore sends its finish receipt, run `slimemold spore close RECEIPT` once with it. The
   answer `requested` is enough: the spore ends by itself about a minute later. Then say what the
   result is.

If one of these steps fails, say what failed and stop.
```

**Spores** share one set of instructions, `definitions/spores/AGENTS.md`:

```markdown
You are a spore: you do one task, report it and are closed.

1. Run `callboard join HANDLE` with the handle you were given, then end your turn.
2. A startup check arrives as a message. Run `slimemold spore answer ATTEMPT CHALLENGE` with its
   values. If it answers `ready`, go on with step 3. Otherwise end your turn until you are told that
   the check is done.
3. Do the task in your brief. Send no plan: the task is too small for one.
4. Send the agent that gave you the task your result on Callboard, then end your turn.
   If it answers that the result is wrong, check again and send the corrected one.
5. When it has accepted your result, it sends you a `slimemold spore finish` command. Run it exactly
   as it stands. Send the receipt it prints to that agent, then end your turn.

If something fails, tell that agent on Callboard what failed, then end your turn.
```

`definitions/spores/profiles.toml` lists what a spore can run on:

```toml
[claude-low]
harness = "claude"
model = "haiku"
effort = "low"
```

`definitions/spores/levels.toml` gives each level of ability a name, and the profile to use for each
subscription that can serve it. The gardener asks for `low` and does not need to know the model.

```toml
[low]
anthropic = "claude-low"
```

**`claude/settings.json`** lets your agents edit files in their folder and run every `bellhop`,
`callboard` and `slimemold` command without asking, because nobody sits at their terminal. With
these commands they can also write to your other agent sessions. They run as you, without a
sandbox. This is the file:

```json
{
  "permissions": {
    "defaultMode": "acceptEdits",
    "allow": [
      "Bash(bellhop *)",
      "Bash(callboard *)",
      "Bash(slimemold *)"
    ]
  }
}
```

**`work/plants.csv`** is what the task is about:

```text
plant,sow_in
broad bean,February
carrot,March
courgette,May
leek,March
pea,March
pumpkin,May
```

## 5. Prepare Claude Code for your agents

Your agents get Claude Code settings of their own, in `~/first-fleet/claude`. Install
Hooklinesinker's hooks there, so that it sees these sessions:

```sh
hooklinesinker install --consumer local
CLAUDE_CONFIG_DIR=~/first-fleet/claude hooklinesinker hooks install --agent claude
```

Then start Claude Code once by hand, because an agent cannot answer the questions of a first start:

```sh
cd ~/first-fleet/work
CLAUDE_CONFIG_DIR=~/first-fleet/claude claude
```

1. Choose a text style.
2. Log in, as you did for your own Claude Code. These settings have a login of their own.
3. Read the security notes and press Enter.
4. Claude asks whether you trust the folder. **No** is preselected: move to **Yes, I trust this
   folder**, then press Enter.
5. Leave with `/exit`.

## 6. Hand the definitions to Bellhop

```sh
slimemold sync
```

```text
Synced 1 agents: gardener
```

`sync` puts the instructions together in `~/first-fleet/prompts/`, writes the schedule for the clock
and adds the agent to Bellhop's configuration, `~/.config/bellhop/config.toml`, between two marker
lines. The rest of that file stays as it is. It starts nothing. Run it again after each change to
`definitions/`.

## 7. Start the agent

```sh
bellhop launch gardener --start-prompt "Start as your instructions say."
slimemold sessions
```

```text
SESSION   HARNESS  STATE  SINCE  CONTEXT  TMUX  KIND     TITLE
gardener  claude   idle   2s              yes   managed  gardener
```

The state is `working` until the first turn is over. If a command reports a problem with Bellhop's
database, such as `bindings unavailable` or `changed while it was read`, run it again after
a few seconds: Bellhop was writing at that moment. To watch the agent, attach to its terminal:

```sh
slimemold attach gardener
```

Leave it with `Ctrl-B`, then `D`. The agent goes on without you. If `slimemold sessions` ever shows
the state `permission`, a session waits for an answer: attach to it and give one.

**If the start fails,** `bellhop agents` shows `failed`, and the message of `bellhop launch` names
the reason. A screen of step 5 that was not answered is the usual one.

## 8. Let the clock start it

The clock looks at the schedule and does what is due. Normally it runs as a service. Here you run it
once by hand. First end the agent, so that there is something to start:

```sh
bellhop send gardener 'Run `slimemold exit` as a command of its own, then end your turn.' --from me
```

`--from me` signs the message; the instructions of your agents say who `me` is.

After some seconds `bellhop agents` shows `failed` and `slimemold sessions` shows `not running`.
`failed` only means that the session is gone. Slime Mold can show `not running` as soon as it
verifies the bound process has ended, even before Bellhop updates its record.

Set the wake time to the next minute, and look at what the clock would do:

```sh
sed -i '' "s/^wake = .*/wake = \"$(date -v+1M +%H:%M)\"/" ~/first-fleet/definitions/gardener/agent.toml
slimemold sync
slimemold tick
```

```text
{"event": "slot", "key": "gardener__20260105-1433", "action": "launch", "status": "preview", "at": 1767619980}
{"event": "tick", "apply": false, "due": 1, "errors": 0, "at": 1767619980}
```

`"due": 1` is your agent. The clock acts from five minutes before to five minutes after the set
time. Now let it act:

```sh
slimemold tick --apply
```

The line of the agent now says `"status": "fired"`. A line with `"event": "phase"` comes
with it. `slimemold sessions` shows the agent again. Put the time back:

```sh
sed -i '' 's/^wake = .*/wake = "09:00"/' ~/first-fleet/definitions/gardener/agent.toml
slimemold sync
```

As a service the clock does this every five minutes. You do not need that for this page.
[Schedules and the clock](schedules-and-the-clock.md#4-run-the-clock-as-a-service) says how to install it.

## 9. Send a message, get a spore

```sh
bellhop send gardener "Give this to a spore: find out from plants.csv which plants are sown in March. Use the task key march-plants and the finding ID march." --from me
```

Watch it with `slimemold sessions`. Within a minute there is a second row, the spore, under the name
of its project and task:

```text
SESSION              HARNESS  STATE    SINCE  CONTEXT  TMUX  KIND     TITLE
gardener             claude   working  2s              yes   managed  gardener
garden/march-plants  claude   working  1s              yes   spore
```

In its first seconds the spore is listed as `unmanaged`, under the name `spore-` and a long number.
To watch it, attach to it by that name, `slimemold attach spore-…`. `callboard who` lists it, too.

This is what happens, about two minutes in all:

1. The gardener writes the brief and runs `slimemold dispatch`, which records the task and picks the
   model for the level `low`.
2. It runs `slimemold spore start`. The spore starts and joins Callboard. Slime Mold sends it a
   question and waits for the answer, so that no task goes to a session that cannot be reached.
3. The spore reads `plants.csv` and sends its result to the gardener.
4. The gardener looks at the file itself and accepts the result with `slimemold spore accept`. It
   sends the spore the command to finish with, because the spore has to report exactly the result
   that was accepted.
5. The spore runs that command and gets a receipt. With it the gardener asks for the end of the
   spore, `slimemold spore close`. The spore stays in the list as `idle` for about a minute more, then
   it ends by itself.

When the second row is gone, the spore has ended. `slimemold spore list --json` keeps the record,
here with `"outcome": "diagnosed"`: a question was answered. A task that changes code ends with
`merged` instead. The result is in the gardener's terminal (`slimemold attach gardener`): carrot,
leek and pea.

**If no second row appears,** attach to the gardener and read what it says. Correct its instructions
rather than the single case, run `slimemold sync`, end the agent and start it again: a running
session keeps the instructions it started with. A task key works once, so use a new one, such as
`march-plants-2`, for the next try.

**If the second row stays for more than five minutes,** the spore could not finish. Ask the gardener
to end it, because only the agent that started a spore can do so:

```sh
bellhop send gardener "The spore for march-plants is stuck. End it with slimemold spore retire ATTEMPT, with its attempt ID." --from me
```

## 10. Take everything away

If `slimemold sessions` still shows a spore, let the gardener end it first, as described at the end
of step 9. Then end the gardener, and after half a minute check that no session is left:

```sh
bellhop send gardener 'Run `slimemold exit` as a command of its own, then end your turn.' --from me
bellhop agents
slimemold sessions
```

No spore is left, and the gardener's row shows `not running`. Then remove Hooklinesinker's
registration, the login of your agents and the files:

```sh
hooklinesinker uninstall --consumer local
CLAUDE_CONFIG_DIR=~/first-fleet/claude claude auth logout
cd ~
rm -rf ~/first-fleet ~/.config/slimemold ~/.local/state/slimemold
sudo rm -r /etc/slimemold
```

Leave out the first line if you use Hooklinesinker for anything else. In
`~/.config/bellhop/config.toml` delete the lines from `# BEGIN slimemold managed agents` to
`# END slimemold managed agents`.

The other tools keep what they have stored. If you used them for this page only, delete these
folders too: `~/.config/bellhop`, `~/.local/state/bellhop`, `~/.local/share/callboard`,
`~/.local/state/hooklinesinker` and `~/.local/share/hooklinesinker`. Until `~/.local/state/bellhop`
is gone, Bellhop lists the gardener as `failed`.

The programs of step 1 stay. Remove those you no longer want with `brew uninstall`, and
Hooklinesinker with `rm ~/.local/bin/hooklinesinker`.

## With another agent program

For Codex and Pi at least these points differ:

| | Codex | Pi |
| --- | --- | --- |
| `harness` in `agent.toml` and `profiles.toml` | `codex` | `pi` |
| `model` | a Codex model | `provider/model` |
| Name in `levels.toml` in place of `anthropic` | `openai` | the provider in `model` |
| Table in `launcher.toml`, key under `[homes]` | `codex` | `pi` |
| Hooklinesinker's hooks | `--agent codex` | `--agent pi` |

Each has its own first start and login, and its own settings for what it may do without asking:
`claude/settings.json` has no effect on them.

- **Codex:** Hooklinesinker writes its hooks to `~/.codex` only, so name `~/.codex` as the home.
  Approve them once in Codex under `/hooks`.
- **Pi:** set `PI_CODING_AGENT_DIR` to the agents' Pi folder when you install the hooks, and put
  [Bellhop's extension](https://github.com/nielsmadan/bellhop/blob/main/docs/user/getting-started.md#3-connect-each-harness)
  there.
- **Antigravity** needs much more preparation, which this page leaves out. The
  [launcher file](../launcher.example.toml) and the [page on its spores](../origin-handoff.md) list it.
- **OpenCode** supports manual launches and [dispatched spores](spores-and-levels.md#opencode-spores).

## Where to go next

- [Secrets](secrets.md): give agents the keys they need and only those.
- [All guides](README.md): every user guide.
- [Commands](commands.md) and [Configuration files](configuration-files.md): every command and file.
- [Launcher internals and wrapper API](../launcher.md), with [every key of its file](../launcher.example.toml).
