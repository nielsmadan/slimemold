# Day-to-day operation

> [!WARNING]
> Slime Mold is pre-alpha. It runs on one Mac today, and commands, files and formats change without
> notice. Follow this page to try it out, not to depend on it.

At the end of this page you can see which agents run and what each is doing, write to one, attach to
watch it and leave without stopping it, talk to a copy while it keeps working, open a fresh session of
your own beside it, and restart or stop one agent. Aside from the temporary sessions you open and
close, nothing here changes your definitions.

**You need:**

- the setup from steps 1 to 7 of [Getting started](getting-started.md), with `~/first-fleet` in
  place, `slimemold` on your `PATH`, and `gardener` running;
- enough room on your Claude subscription for a few turns on `haiku` if you paste the message steps.

If you want to stop the whole fleet and keep it stopped, follow
[Pausing and stopping](pausing-and-stopping.md) instead.

> [!NOTE]
> The live parts of this page were tried in an empty throwaway home with Claude Code 2.1.355,
> tmux 3.8, Bellhop 0.7.0, Callboard 0.8.0 and Hooklinesinker 1.10.0. These parts were **not** run:
>
> - starting a stopped agent from `slimemold attach NAME`, because auto-start reads the account's
>   default `~/.config/slimemold/config.toml` and Bellhop store rather than a throwaway home;
> - `slimemold attach NAME --fork` and `slimemold attach NAME --side`, for the same reason: both
>   use the account's default config and state directory;
> - `slimemold restart NAME --apply` (and `--all`, `--force`, `--force-unseen`), which require a
>   configured recipient list, the clock policy and the account's default config;
> - project-name routing through `tasks.toml`, Codex and Pi sessions, and `attached-idle.toml`.
>
> Those sections come from the code and `--help`.

## 1. See who runs and what each is doing

```sh
slimemold sessions
```

```text
SESSION   HARNESS  STATE  SINCE  CONTEXT  TMUX  KIND     TITLE
gardener  claude   idle   4s              yes   managed  gardener
```

`slimemold sessions` lists every configured agent in name order, then any other live session it can
verify on this Mac. It changes nothing. For each configured agent, the session comes from Bellhop's
binding, and the state comes from Hooklinesinker.

| Column | What it shows |
| --- | --- |
| `SESSION` | Agent name, `project/task` for a verified spore, or a Callboard handle / tmux name / session ID for another session |
| `HARNESS` | The agent program (`claude`, `codex`, `pi`, `antigravity` or `opencode`) |
| `STATE` | Current phase (see the table below), with a problem from the last failed turn in parentheses |
| `SINCE` | How long ago that state was observed (`s`, `m`, `h` or `d`) |
| `CONTEXT` | How full the context window is, when the agent program reports it |
| `TMUX` | `yes` when the bound pane can be attached to, blank when it cannot, or `?` when tmux could not be checked |
| `KIND` | `managed` (configured agent), `spore` (verified against its dispatch record), `side` (side session), `fork` (copy), or `unmanaged` (anything else) |
| `TITLE` | The conversation title, or the fork or side-session name and topic |

What `STATE` means for you:

| `STATE` | Meaning and what to do |
| --- | --- |
| `idle` | Waiting for input; safe to write to or restart |
| `working` | In the middle of a turn; messages wait until it is idle unless you send them with `--urgency now` |
| `permission` | Waiting for an answer at its prompt; attach to it and respond |
| `not running` | Bellhop has no live binding for the agent, or Slime Mold verified that the bound process ended |
| `unknown` | Bellhop's store could not be read, or the bound session has no single verified Hooklinesinker report and Slime Mold could not verify its exit |

Hooklinesinker may also report other phases (such as compacting). A spore shows as `unmanaged` under
`spore-` and 32 lowercase hex characters during its first seconds, until its startup check settles
and Slime Mold can verify that the native session belongs to the task. If the dispatch database
changes during the listing, Slime Mold tries once more. If it changes again, the listing keeps
the native names and reports `dispatch session identities unavailable`.

For scripts, add `--json`. It prints one object with `schema_version` 1, `sessions` and `problems`,
and exits 0 even when a source could not be read. In plain output, problems go to standard error as
`problem: ...`.

**If `slimemold sessions` prints a Bellhop database problem** such as `bindings unavailable` or
`changed while it was read`, run it again after a few seconds: Bellhop was writing at that
moment.

## 2. Write to an agent

```sh
bellhop send gardener "List the plants in plants.csv sown in March." --from me
```

```text
bh_93bb69f3bba1 sent -> gardener (later)
```

Bellhop delivers the text into `gardener`'s running tmux pane. It may print `pending -> gardener`
instead of `sent` while delivery is queued. `--from me` signs the message as coming from you; the
example's `definitions/AGENTS.md` tells your agents who `me` is and that you read replies in their
terminal (see step 3 for `slimemold attach gardener`).

| Option | When to use it |
| --- | --- |
| `--urgency idle` | Default: wait until the session is idle |
| `--urgency now` | Interrupt the current turn immediately |
| `--urgency hold` | Store the message for the agent's `bellhop inbox` instead of pushing it into the pane |
| `--wake` | Start the agent if no session of it is running (fails if starts are paused) |
| `--confirm SECONDS` | Wait for the message to appear in the receiver's transcript |

To send multi-line text, omit the message argument and pipe it on standard input. To check whether
a message was delivered, pass the ID that `bellhop send` printed to `bellhop status`:

```sh
bellhop status bh_93bb69f3bba1
```

```text
bh_93bb69f3bba1 confirmed -> gardener (later)
```

**If the agent does not react,** run `slimemold sessions`: if it is `working`, `--urgency idle`
waits for the turn to finish; if it is `permission`, attach and answer the prompt; if it is
`not running`, start it first (or pass `--wake`).

## 3. Attach and leave

To watch `gardener` or type directly in its terminal:

```sh
slimemold attach gardener
```

Slime Mold verifies the tmux server, session, pane and running process Bellhop recorded, then
replaces itself with `tmux attach-session`. Press `Ctrl-B`, then `D` to detach. The agent keeps
running without you.

To choose from a list instead of typing a name, run:

```sh
slimemold attach
```

On a normal terminal (`stdin` and `stdout` both terminals, `TERM` not empty or `dumb`), this opens a
search picker listing your configured agents (running ones to attach to, stopped ones marked
`[start]` with `start` in the `TMUX` column) and any running side sessions and forks of configured
agents:

```text
>
           SESSION   HARNESS  STATE  SINCE  CONTEXT  TMUX  KIND     TITLE
>          gardener  claude   idle   17s             yes   managed  gardener

1 of 1  Up/Down move, Enter choose, Esc leave
```

Type to narrow by name, move with `Up`/`Down` (or `Ctrl-P`/`Ctrl-N`), press `Enter` to choose, or
`Esc`/`Ctrl-C` to leave without changing anything (exit 1).

When standard output is not a terminal, or `TERM` is `dumb` or unset (standard input must still be a
terminal), `slimemold attach` prints a numbered menu that also includes spores and other unmanaged
sessions (adding a `CONVERSATION` column when attach choices collide). Type the number and press
`Enter`.

### If the agent is not running

For a configured agent with no live Bellhop binding, `slimemold attach NAME` starts it using the
same `bellhop launch` path the clock uses, waits up to 150 seconds, and attaches once its pane is
verified:

```text
slimemold attach: gardener is not running; starting it and attaching once it is ready (up to 150 seconds)
```

In the picker or numbered menu, choosing a `[start]` agent first asks
`Start it and attach? [y/N]`. Anything other than `y` or `yes` starts nothing.

`attach` refuses to start an agent (exit 2, or 75 when paused and 69 when the pause cannot be
checked) when standard input is not a terminal, when called from inside an agent's session, when
starts are paused or cannot be checked, when another `attach` start, `cycle` command or `restart`
holds the lock, when the agent waits for its provider, when a clock launch or restart for an agent
on the recipient list is in its window (5 minutes before to 6 minutes after, or up to 36 minutes
after for an issued restart), when an earlier or interrupted `slimemold restart` of it is
unfinished, or when Bellhop's binding is unclear. If Bellhop had already started the session,
`attach-start` logs `found-running` with `found_cause`. The start fails with exit 3, times out with
exit 4 (check `slimemold sessions`, it may still come up), and exits 130 on `Ctrl-C`.

### Other names `attach` accepts

- **A running spore or unmanaged session:** pass its exact local Callboard handle (not its tmux
  session name), or pick it from the numbered menu.
- **A project name:** if `tasks.toml` beside your sync config maps projects to agents under
  `[recipients]`, `slimemold attach PROJECT` resolves to that agent (including with `--fork` and
  `--side`). It must be a complete [waiting-tasks](configuration-files.md#taskstoml) file, and placing
  it there turns on waiting-tasks checks. For plain `attach`, an exact agent name or attachable
  session wins over a project name; for `--fork` and `--side`, an exact agent name wins.

### While you are attached

- The clock's nudge skips any member whose tmux session has an attached client.
- A scheduled `launch` (`wake` or `keepalive`) leaves a running session alone.
- A scheduled restart and `cycle shutdown` still ask the session to save and exit; you see the
  notice arrive in the pane.
- Messages from Bellhop and the poll still arrive as usual.

**If `attach` says it cannot verify a tmux session or the agent has no tmux session,** run
`slimemold sessions` and check the `TMUX` column. A tmux session that merely shares the agent's
name does not count: it must be the exact server, session, pane and process Bellhop recorded.

## 4. Talk to a copy while the original works on

```sh
slimemold attach gardener --fork
```

```text
slimemold attach: copying the conversation of gardener
Fork gardener-fork-1 of gardener. The copy ends with the turn completed at 2026-12-20 09:30, 4 min ago.
```

`attach --fork` copies the conversation up to the last completed turn, starts the copy in its own
tmux session (`gardener-fork-1`, then `-2`, and so on, never reusing numbers), and attaches you to
it. The original agent keeps working and notices nothing.

The copy uses the agent's prompt file, model and effort, plus a notice telling it that it is a fork
for a person at this terminal and must never join, answer or send as `gardener`.

What it copies depends on the agent's state:

- **Running with a completed turn:** copies the live session up to that turn, even mid-turn.
- **Running without a copyable live session** (no completed turn yet, still starting, Hooklinesinker
  problem, over 128 MiB, Antigravity, or damaged transcript): copies the newest earlier ended
  session from the launch records instead, and tells you why.
- **Not running:** copies the newest earlier ended session on Claude Code, Codex or Pi without
  starting the agent.

Press `Ctrl-B`, then `D` to leave the copy running. Running `slimemold attach gardener --fork` again
returns to the open copy (as do `slimemold attach gardener-fork-1` and bare `slimemold attach`). To
make a second copy while one is still open, pass `--new`:

```sh
slimemold attach gardener --fork --new
```

**You also need** [Ringleader](https://github.com/nielsmadan/ringleader) (`rl`) on your `PATH` (or
named under `[fork]` in `config.toml`; default verified-targets cache is `verified-targets.json`),
and `node` on the launcher's `PATH` for Pi. Codex forks refuse the effort `persistent` and refuse
`CODEX_SQLITE_HOME` / `sqlite_home`. Compressed `.jsonl.zst` transcripts are refused. Antigravity
sessions themselves cannot be forked (an agent currently on Antigravity falls back to its newest
earlier Claude Code, Codex or Pi session, if it has one).

`attach` also reads a private snapshot of Callboard's database when it has a nonempty write-ahead
log (256 MiB limit on the database and log together); if they exceed that limit, use `tmux`
directly.

For creating a fork from a Ringleader receipt (`version: 1`, `harness`: `"claude-code"`, `"codex"`,
or `"pi"`) directly, see [`slimemold fork start`](commands.md#fork-start). When choosing a conversation to copy, `attach --fork`
tries up to 10 archived ended sessions via `rl session locate --source <harness> <id> --json`, joins
Codex `history_base` rollouts (reading `state_5.sqlite` `threads.model_provider` first and falling
back to `session_meta.model_provider` for an archived ended session whose row is gone), retries
`rl doctor --verify-conversion` once on `! ` warnings, and checks `rl data exclusions --check`
before opening (retrying once on `registry_busy` and accepting `already_created` idempotently). It
passes `XDG_DATA_HOME` and refuses `CODEX_SQLITE_HOME`. `fork start` returns one JSON refusal
(`invalid_request` exit 2; `paused` exit 75; `start_unavailable` exit 69; `invalid_receipt`,
`launcher_unusable`, `tmux_unavailable`, `state_unusable`, `busy` exit 1 — all eight retryable
without starting — and terminal exit 1 codes `start_failed`, `fork_gone`, `receipt_changed`,
`other_server`, `unsure`). Fork and side-session records stay `schema_version` 1 in
`~/.local/state/slimemold/clock/fork-starts/` (ignoring `XDG_STATE_HOME` and `HOME` in the calling
shell; keep it so a second call never starts a duplicate session) and `side-sessions/`, with
monotonic `counters.json` files (ignored by older builds; damaged file refused).

For Codex forks, `effort = "ultra"` maps to the wire value and `--notice-file` is capped at 256 KiB
UTF-8; `models_cache.json` supplies `notice.model_migrations` when present. Pi forks pass
`--slimemold-exact-model` and `--slimemold-fork-ready` (3-second startup check).

## 5. Open a fresh session beside an agent

```sh
slimemold attach gardener --side --topic "spring-beds"
```

```text
Side session gardener-go-1-spring-beds of gardener. Topic: spring-beds
```

`attach --side` starts a fresh, empty session with `gardener`'s prompt file, model and effort, in a
tmux session named `NAME-go-<number>` (or `NAME-go-<number>-<topic>` with `--topic`, e.g.
`lead-a-go-4` or `lead-a-go-4-backups`; `--topic` takes up to 120 printable characters on one line;
the session name is capped at 40 characters and the prefix at 24 characters, dropping hyphens from
`go-<digits>`/`fork-<digits>` to avoid collisions). Unlike `--fork`, it copies no conversation, needs
no Ringleader, and works whether or not `gardener` is running.

The session is told its own name towards other agents, that `gardener` does not hear what is said
there, and that it must never join, answer or send as `gardener`. Every call opens a new side
session.

Press `Ctrl-B`, then `D` to leave it running. Return with `slimemold attach gardener-go-1-spring-beds`
or bare `slimemold attach`. `slimemold sessions` lists it with `KIND` set to `side`. When you are
done, exit with the agent program's own exit command (for example `/exit` in Claude Code):
`slimemold exit` refuses inside a side session.

`attach --side` supports Claude Code, Codex (except effort `persistent`) and Pi; it refuses
Antigravity and refuses without a terminal, when starts are paused, or when called from inside an
agent session.

Forgotten side sessions and forks stay open unless you configure
[`attached-idle.toml`](configuration-files.md#attached-idletoml) beside your sync config. When set,
`exclusion_command` receives `{session}` as `<harness>:<session ID>` (closed stdin, 5 s timeout,
expecting `{"excluded": true|false}`; failure treats the session as `unclear` without capturing the
pane). Only sessions carrying the `@slimemold_fork` pane mark are eligible. Missing `lastPromptAt`
fields, `awaitingUser = true`, or active `backgroundTasks`/`scheduledWakeups` hold closure, and
Claude dim suggestions (SGR 2) are ignored with an `if-shell` guard. Ordinary `ended` and `unclear`
notices are recorded in clock history (state in `attached-idle.json` under `attached-idle.lock`).

## 6. Restart one agent

How you restart depends on whether you have configured the clock's recipient list
(`recipients.toml` or `clock_recipients` in `/etc/slimemold/clock.toml`).

### With the recipient list (one command)

First preview what would happen (writes nothing, asks nobody):

```sh
slimemold restart gardener
```

Then run it from your terminal, outside any agent session (or from an agent listed in
`/etc/slimemold/restart.toml`, for one other agent on the recipient list):

```sh
slimemold restart gardener --apply
```

```text
gardener (0a0a0a0a): asked to save and exit
gardener: restarted (session 1b1b1b1b)
1 of 1 agents have a fresh session.
```

`restart` sends the clock's restart notice, waits up to 270 seconds for the old session to exit, and
starts a fresh session on the definitions from your last `slimemold sync`. A named agent that is not
running is started. To restart every running agent a few at a time, replace `gardener` with `--all`
(agents not on the recipient list or waiting for their provider are left out).

If the old session still runs after 270 seconds, `restart` leaves it alone and prints the command
that would end it:

- **`--force`:** after 270 seconds, closes the tmux pane if the session has had its notice for at
  least 60 seconds (waiting the rest of that minute if the notice arrived late). **That cannot be
  undone, and unsaved work in that session is lost.**
- **`--force-unseen`:** same as `--force`, but also ends a session whose notice was never found in
  its transcript (for example, one that hung).

Add `--json` for one JSON document on standard output (progress goes to standard error). Exit codes:
0 all done (or preview), 1 failure, 2 refused (nothing done), 3 not finished (some agent is
`not restarted`, `not back` or `not reached`), 130 interrupted. `restart` refuses while starts are paused. Forced ends are recorded in `restart.forced.json`;
`slimemold log` logs `restart-request` (`ending`, `asked_by`, and top-level `by` naming the caller
agent or user) and `restart-result`. After interruption, `--all` skips agents restarted
within the last hour; an applied service tick takes over killed runs from `restart.json` within 30
minutes. One group holds the clock lock for at most 25 minutes; a pause ends waits within seconds.
An agent that opens a new session inside the same process (such as a clear command) reports
`not restarted`.

When an administrator installs `/etc/slimemold/restart.toml` with `callers = ["name", ...]`, a
listed agent may run `slimemold restart NAME --apply` (also with `--force` or `--force-unseen`) for
one other agent on the recipient list while starts are allowed, even without a terminal. It may
never pass `--all` or restart itself. A missing file keeps the terminal-only rule; a malformed or
unprotected file refuses agents with the reason and does not stop the clock or a person at a
terminal. If the caller's process cannot be traced to either a bound session or no session, the
command refuses.

The command waits up to 270 seconds for the old session to exit. If a caller's shell command has a
shorter time limit and is killed mid-run, progress lines already written remain (each line is
flushed immediately), but no final verdict line (or `--json` document on stdout) is printed; on
`SIGINT`, it prints the interruption message and exits 130. Running `slimemold restart NAME --apply`
again continues: if the old session has already exited it starts the replacement, and if it still
runs with at least 270 seconds left in its 5-minute notice window it joins the open slot without
sending a second notice (otherwise it asks under a fresh slot). An applied clock tick also starts an
agent recorded in `restart.json` that exits within 30 minutes.

Because `restart` holds the cycle lock throughout, a second caller for the same agent—or a caller
whose own `slimemold restart` command is already running—waits up to 2.5 seconds and then exits 2
with `refused: a cycle command, an attach start or another restart is running; try again in a
moment`. If a scheduled clock restart holds only the tick lock, `restart` waits up to 10 minutes
for the tick to release it.

### Without the recipient list (two commands)

In the [Getting started](getting-started.md) setup there is no recipient list yet, so end the agent
and start it again by hand:

```sh
bellhop send gardener 'Run `slimemold exit` as a command of its own, then end your turn.' --from me
```

Wait until `bellhop agents` shows `failed` and `slimemold sessions` shows `not running` (`failed`
only means the session ended). If the agent refuses to run `slimemold exit`, attach with
`slimemold attach gardener`, type `/exit`, and press `Enter`. Then start it again:

```sh
bellhop launch gardener --start-prompt "Start as your instructions say."
```

## 7. Stop one agent

To stop a single agent and leave it stopped, ask it to run `slimemold exit` (or attach and type
`/exit`) as above, and do not run `bellhop launch`. Note that if the agent has a `wake` or
`keepalive` time in `agent.toml`, or if another agent sends it a direct message with waking enabled,
it can start again later. To stop everything and keep it stopped, follow
[Pausing and stopping](pausing-and-stopping.md).

## Where to go next

- [Pausing and stopping](pausing-and-stopping.md): stop all starts, end running sessions, and bring
  the fleet back.
- [Schedules and the clock](schedules-and-the-clock.md): `wake`, `restart`, the recipient list,
  nudges, and running the clock as a service.
- [All guides](README.md): spores, alerts and the rest of the user guides.
- [Commands](commands.md): complete options, JSON fields and exit codes for `sessions`, `attach`,
  `fork start` and `restart`.
- [Configuration files](configuration-files.md#attached-idletoml): `attached-idle.toml` keys.
