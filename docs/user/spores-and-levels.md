# Spores and levels

> [!WARNING]
> Slime Mold is pre-alpha. It runs on one Mac today, and commands, files and formats change without
> notice. Follow this page to try it out, not to depend on it.

At the end of this page you can hand self-contained tasks to *spores* (short-lived agent sessions),
follow them from brief to close, handle stuck or dropped attempts, choose models by level across
subscriptions, and compare those models with benchmark figures. You also have the
[`examples/project-leads`](../../examples/project-leads) example for two repositories with one lead
each and three spore levels. Running the commands leaves dispatch records in
`~/.local/state/slimemold/clock/dispatch.sqlite3` until you remove them; the example files stay in
the repository.

**You need:**

- the setup from [Getting started](getting-started.md), with `~/first-fleet` in place, `slimemold`
  on your `PATH`, and `gardener` running;
- enough room on your Claude subscription for one or two turns of a `haiku` spore. If
  `~/.config/slimemold` belongs to a fleet you depend on rather than the Getting started example, do
  not run the trial task against it: dispatch writes to its `dispatch.sqlite3` and starts a spore
  session there.

> [!NOTE]
> This page was tried in empty throwaway homes with Claude Code 2.1.355, tmux 3.8, Bellhop 0.7.0,
> Callboard 0.8.0 and Hooklinesinker 1.10.0:
>
> - `examples/project-leads` rendered with `slimemold sync` (2 agents, 3 levels), and
>   `slimemold models` / `models --json` / `spore list --json` ran in the empty home;
> - one `gardener` diagnosis spore (`march-plants`, `claude-low`) ran from dispatch through
>   `spore start`, `spore answer`, `spore accept`, `spore finish`, `spore close` (`requested`) and
>   automatic exit after Claude's `idle_prompt` (~1 min). Before the next clock check,
>   `slimemold spore list --json` showed `exited_at: null` and `outcome: "diagnosed"`.
>
> A separate OpenCode 2.2.5 run used standalone spores behind a staying injector with a local model
> stub: only the addressed root with the correct reply received its brief, and concurrent sibling
> spores remained reachable through `spore finish`, `spore close`, live `spore retire`, and
> failed-start leftover reporting and retirement. See [OpenCode spores](#opencode-spores).
>
> These parts were **not** run and are described from the code:
>
> - `slimemold models refresh` (requires `ARTIFICIAL_ANALYSIS_KEY`) and the daily
>   `clock-service.toml` refresh;
> - code tasks (`spore claim`, `pr claim`, `accept --merged`, `finish --merged`);
> - `spore drop`, `spore retire`, failed-start retirement, `worker-idle` / `worker-silent` poll
>   notices, `clock-nudge`, and multi-subscription pacing selection;
> - Codex, Pi and Antigravity spores.

## 1. Hand out a task and follow it to the end

A spore gets one task with a written brief, does the work, reports the result and exits. You hand
the task to the lead by message; the lead then runs Slime Mold's spore commands from its own *bound
session* (a session Bellhop started and tracks under that agent's name, such as `gardener`).

**What you run.** Send `gardener` a task (just as in [Getting started](getting-started.md#9-send-a-message-get-a-spore)):

```sh
bellhop send gardener "Give this to a spore: find out from plants.csv which plants are sown in March. Use the task key march-plants and the finding ID march." --from me
```

Watch it with `slimemold sessions`. Within a minute a second row appears: first as `unmanaged`
under `spore-ATTEMPT`, then as `garden/march-plants` with kind `spore`. When that row is gone, the
spore has finished and exited; attach to `gardener` with `slimemold attach gardener` to read the
result (leave with `Ctrl-B`, then `D`).

The numbered commands below are what **the lead** runs inside its own session. Read them to follow
what happens, or put them into a lead's `AGENTS.md`.

Four words appear in every step:

- **task key:** a name you pick for one task within a project (for example `march-plants`);
- **finding ID:** a short name for one question a diagnosis task answers (for example `march`);
- **attempt ID:** the 32-character hex ID of one spore start;
- **receipt:** a 32-character hex ID returned by `dispatch` (to start a spore) or by `spore finish`
  (to close it).

### Diagnosis task (what `gardener` runs)

1. **Write the brief.** Put what to find out, the project, and each finding ID into a UTF-8 file
   (up to 16,384 bytes):

   ```sh
   cat <<'EOF' > brief.md
   Read plants.csv and list the plants sown in March, sorted alphabetically and joined with commas.
   Report under finding ID: march
   EOF
   ```

2. **Dispatch the task.** From the lead's session:

   ```sh
   slimemold dispatch --project garden --task march-plants --level low --brief brief.md
   ```

   This copies `brief.md` into `dispatch.sqlite3`, picks a profile from `spores/levels.toml`, and
   prints a JSON receipt containing `receipt`, `level`, `profile`, `subscription`, `priority` and
   `reason`. Without `spores/levels.toml`, pass `--profile NAME` from `spores/profiles.toml`
   instead of `--level`.

3. **Start the spore.** Still from the lead's session:

   ```sh
   slimemold spore start --wait RECEIPT
   ```

   With `--wait`, `spore start` launches the spore and waits until its startup check settles,
   then prints JSON with `attempt`, `state` (`ready`, `failed`, `paused` or `unavailable`),
   `detail` and `session` (the verified native session ID when `ready`). Without `--wait`, it also
   returns `attempt` and `state: "waiting"` while the handshake is still in progress. In its first
   seconds `slimemold sessions` shows the spore as `unmanaged` (`spore-...`); once ready it appears
   as `garden/march-plants` with kind `spore`.

   Inside the new spore, Slime Mold sends a startup check message. The spore joins Callboard with
   its assigned handle, ends its turn so Bellhop can deliver the check, and answers:

   ```sh
   slimemold spore answer ATTEMPT CHALLENGE
   ```

   Once `spore answer` prints `ready` (or a message says the startup check is done), the spore
   starts on the brief.

4. **Wait for the result, then check it yourself.** End the lead's turn; the spore sends its result
   on Callboard. Inspect the underlying file or source yourself before accepting.

5. **Accept the result.** From the lead's session, repeat `--diagnosed` for every required
   finding ID, passing the exact checked result string and where you checked it:

   ```sh
   slimemold spore accept ATTEMPT --diagnosed march 'carrot, leek, pea' 'plants.csv:2-6'
   ```

6. **Ask the spore to finish.** Send the spore the **exact** `slimemold spore finish` command,
   character for character (repeating `--diagnosed` for every finding). `--summary` is free text for
   the record; naming the agent program, provider and model is a useful convention:

   ```sh
   slimemold spore finish --diagnosed march 'carrot, leek, pea' --summary 'Checked plants.csv. Ran on Claude, anthropic, haiku.'
   ```

   Do not paraphrase `RESULT`: `spore finish` compares each finding value byte for byte against what
   `spore accept` recorded. If they differ, it refuses with:

   ```text
   report does not match the task's completion evidence: march: accepted 'carrot, leek, pea', reported 'carrot,leek,pea'
   ```

   The spore runs the command from its own session and sends you the finish receipt it prints.

7. **Close the spore.** From the lead's session:

   ```sh
   slimemold spore close FINISH_RECEIPT
   ```

   It prints JSON with `receipt` and `state`: `requested`, `accepted` or `exited`. `requested` is
   enough: a Claude spore normally ends about a minute later (after Claude emits its `idle_prompt`
   notification). Each applied tick checks for the exit. Use `slimemold spore list --json` to see
   when Slime Mold verified it.

### Code task (pull requests)

For a task that opens pull requests instead of answering a question, steps 1–3 and 7 stay the same,
and steps 4–6 change:

1. As the spore opens each pull request, it claims the URL from its ready session:

   ```sh
   slimemold spore claim https://github.com/owner/sprout/pull/12
   ```

   It prints `{"attempt": "...", "repo": "owner/sprout", "number": 12, "status": "claimed"}`.

2. After the pull requests are merged, the lead verifies the change and records the full set of
   accepted pull requests (repeating `--merged` for each pull request):

   ```sh
   slimemold spore accept ATTEMPT --merged https://github.com/owner/sprout/pull/12
   ```

3. The spore reports every accepted pull request with its full 40-character **merge commit** (not
   the pull request's head commit), repeating `--merged` for each:

   ```sh
   slimemold spore finish --merged https://github.com/owner/sprout/pull/12 0123456789abcdef0123456789abcdef01234567 --summary 'Merged fix. Ran on Claude, anthropic, haiku.'
   ```

4. The lead closes the spore with `slimemold spore close FINISH_RECEIPT`.

### Check what was recorded

From any shell:

```sh
slimemold spore list --json
```

This read-only command prints `schema_version` (`1`) and `dispatches`, one entry per request, with
`project`, `task`, `receipt`, `attempt`, `profile`, `outcome` (`waiting`, `starting`, `ready`,
`merged`, `diagnosed`, `dropped`, `failed` or `retired`) and `pulls`. Dispatches made with
`--level` also include `level`, `subscription`, `priority` and `reason`.

## 2. When a spore stalls, stays quiet or has to be dropped

**`slimemold dispatch` exits `3`.** No subscription has room right now (either all are out/full or
at their reserve, or all usable ones are at `slow` or `stop`). Nothing was recorded. The message
prints when to try again. For a high-priority task or to finish work already started, pass
`--priority high` if the only hold is `slow`/`stop`.

**`spore start` stays `waiting` or fails.**

- If Bellhop, Callboard or Hooklinesinker could not be read, no failure is recorded: the attempt
  stays `waiting`. Run `slimemold spore start --wait RECEIPT` again with the same receipt once the
  service responds.
- If the spore's original process could not be verified and a startup process-list read
  failed, the failed reply includes the timeout limit or the `ps` error. The diagnostic is
  saved under `spore-start-notes/ATTEMPT.txt` in the clock state directory.
- If the start policy is paused, `spore start` reports the hold reason and leaves the request
  retryable.
- If `spore start` prints `failed`, do not retry that receipt. Dispatch a fresh task under a new
  task key (for example `march-plants-2`) after checking that the old spore exited.

**Idle or silent notices.** If you enable `worker-idle.toml` beside `poll.toml`, the clock watches
running spores and sends Callboard DMs to the dispatching lead:

- **`worker-idle`:** the spore has been idle with zero subagents for `idle_minutes` (default 15).
  The DM names the task and `(attempt ATTEMPT)`. Attach with `slimemold attach spore-ATTEMPT` (or
  run `slimemold attach` with no arguments to pick it from the list) to read what it is waiting for,
  or ask it to finish or report what blocked it. Do not pass `PROJECT/TASK`: `slimemold attach`
  rejects names containing `/`.
- **`worker-silent`:** after `silent_minutes` (default 60) with no activity, the clock first wakes
  the spore with one harmless Bellhop message; if nothing happens 15 minutes later, it notifies the
  lead. A spore sitting at a **permission prompt** notifies its lead after 15 minutes (no wake is
  sent, because a message cannot answer a prompt). A stalled subagent also triggers a notice after
  `silent_minutes`.

**Drop an active task.** Only the agent that started a spore can drop it. Tell the lead to drop
it by message:

```sh
bellhop send gardener "Drop the spore for march-plants (attempt ATTEMPT): the task is no longer needed. Use slimemold spore drop ATTEMPT --reason \"WHY\", send it the finish command with --dropped DECISION, and close it." --from me
```

Inside its own session, the lead records a drop decision:

```sh
slimemold spore drop ATTEMPT --reason "The upstream change made this task unnecessary."
```

This prints JSON with `attempt` and `decision`. The lead sends the decision ID to the spore so it
finishes cleanly:

```sh
slimemold spore finish --dropped DECISION --summary 'Withdrawn by lead. Ran on Claude, anthropic, haiku.'
```

Then the lead closes it with `slimemold spore close FINISH_RECEIPT`. If the task was dropped before
admission, `drop` prevents it from starting.

**Retire an unfinished or stuck spore.** Only the agent that started a spore can retire it. If a
spore cannot run `spore finish` (or failed during startup with a pinned process), ask the lead to
retire it:

```sh
bellhop send gardener "The spore for march-plants is stuck. End it with slimemold spore retire ATTEMPT, with its attempt ID." --from me
```

Inside its own session, the lead runs `slimemold spore retire` with the **attempt ID**:

```sh
slimemold spore retire ATTEMPT_ID
```

It prints `attempt`, `receipt`, `state` (`requested`, `accepted` or `exited`) and `queued`.
Retirement never forces a stop and never wakes the spore; it blocks any future `finish`, `claim`,
`accept` or `drop` on that attempt. Check progress by repeating the same command.

**If `slimemold spore close` stays `requested`**, read the line it prints on stderr: it tells you
whether Hooklinesinker sees an active turn, running subagents, background tasks, scheduled wakeups
or an idle wait.

## 3. Profiles, levels and how Slime Mold chooses

**`definitions/spores/profiles.toml`** lists the concrete agent programs, models and effort levels
a spore may run on:

```toml
[claude-low]
harness = "claude"
model = "haiku"
effort = "low"

[claude-mid]
harness = "claude"
model = "sonnet"
effort = "medium"

[claude-high]
harness = "claude"
model = "opus"
effort = "high"
```

Valid keys per profile are `harness`, `model`, `effort` and optional `trains_on_requests` (see
[Sandboxes and private projects](sandboxes-and-private-projects.md)). For `pi` and `opencode`,
write `model` as `provider/model`. See [OpenCode spores](#opencode-spores) for setup and startup.

**`definitions/spores/levels.toml`** maps abstract level names to one profile per subscription:

```toml
[low]
anthropic = "claude-low"

[mid]
anthropic = "claude-mid"

[high]
anthropic = "claude-high"
```

To let a level fall back across providers, add another subscription key under the same level (for
example `openai = "codex-mid"` or `google = "antigravity-mid"`). `slimemold sync` checks that every
profile exists in `profiles.toml` and belongs to that provider.

When a lead runs `slimemold dispatch ... --level mid`:

1. Slime Mold removes any profile disallowed by `spores/projects.toml` (if configured).
2. It skips providers marked out and subscriptions whose short window is full, that have only the
   `[use_up]` rest left before their reset, or that are at their `reserve` until a reset.
3. At `slow` or `stop`, a subscription waits. If no usable subscription remains and `--priority` is
   `normal` (the default), `dispatch` exits `3` without recording a request. With `--priority high`,
   it chooses among the remaining non-out, non-full subscriptions.
4. A subscription being used up before its reset (`[use_up]` in `pace.toml`) goes first, the
   earliest reset before the others. Otherwise, among candidates with known pacing figures, it finds
   the one with the most room. It keeps the previous subscription chosen for that flow if it is
   within 5 percentage points of the best; otherwise it picks the one that resets soonest among
   those within 5 points.
5. An unknown figure ranks last. Without `pace.toml` or any known figures, it picks the first
   available subscription in the file's order. (See [Usage and limits](usage-and-limits.md) for
   pacing levels `ok`/`slow`/`stop`, `out`/`full` and `pace.toml`.)

Repeating the exact same `dispatch` command (same project, task, agent session, level or profile,
and brief text) recovers the original receipt even if pacing figures changed. Passing a different
request for the same project and task key fails and leaves the original brief untouched.

## 4. Compare models with benchmark figures

Run:

```sh
slimemold models
```

This read-only command joins `spores/profiles.toml` with `spores/levels.toml` and shows any saved
benchmark figures from `<state-dir>/models.json`:

- `SCORE`: intelligence index score from Artificial Analysis;
- `$/TASK`: benchmark API cost per task (not your subscription cost);
- `BEATEN BY`: the highest-scoring model by the same creator that scores strictly higher at a
  strictly lower benchmark cost per task (`-` when none exists or values are missing).

Without saved data it prints `Status: off  Fetched: never` and shows `no value` in the numeric
columns:

```text
Status: off  Fetched: never

PROFILE      LEVEL  PROVIDER   MODEL   EFFORT  SCORE     $/TASK    BEATEN BY
claude-low   low    anthropic  haiku   low     no value  no value  -
claude-mid   mid    anthropic  sonnet  medium  no value  no value  -
claude-high  high   anthropic  opus    high    no value  no value  -

Source: Artificial Analysis (https://artificialanalysis.ai)
Costs are API prices of a benchmark task, not subscription costs.
```

It never opens the network or reads an API key.

To pull figures yourself or daily from the clock service, set `ARTIFICIAL_ANALYSIS_KEY` and use
`slimemold models refresh`. See
[Model benchmarks in full](#model-benchmarks-models-and-models-refresh).

Benchmark data comes from [Artificial Analysis](https://artificialanalysis.ai) (internal use only
with attribution). Costs are API prices of a benchmark task, not subscription costs.

## Example: project leads

[`examples/project-leads`](../../examples/project-leads) sets up two made-up repositories
(`sprout` and `compost`) with one lead each, one level file with three levels (`low`, `mid`,
`high`), and the smallest `poll.toml` for both repositories (see [GitHub poll](github-poll.md)).

**`config/config.toml`:**

```toml
agents_dir = "~/project-leads/definitions"
prompt_dir = "~/project-leads/prompts"
launcher_file = "~/.config/slimemold/launcher.toml"
bellhop_config = "~/.config/bellhop/config.toml"
schedule_file = "~/project-leads/jobs.schedule"
default_cwd = "~/project-leads/repos"

[homes]
claude = "~/project-leads/claude"
```

**`config/poll.toml`:**

```toml
dev = "fleet-dev"
maintainer = "pat"
alerts_room = "alerts"

[repo."owner/sprout"]
lead = "sprout-lead"
review = "author"

[repo."owner/compost"]
lead = "compost-lead"
review = "author"
```

**`config/launcher.toml`:**

```toml
path_first = ["~/project-leads/prefix/bin", "~/.local/bin", "/opt/homebrew/bin"]

[claude]
home = "~/project-leads/claude"
```

**`definitions/AGENTS.md`:**

```markdown
You are part of a small fleet of coding agents on one Mac. Nobody answers questions in your
terminal, so never wait there.

Run one command at a time, without `;`, `&&` or a pipe.

Agents write to each other on Callboard. `callboard dm NAME "TEXT"` sends a message.
`callboard inbox` shows who wrote to you, and `callboard read @NAME` what NAME wrote.

A message `from me` comes from the person who runs the fleet. When `me` asks you to end your
session, run `slimemold exit` as a command of its own.
```

**`definitions/sprout-lead/agent.toml`:**

```toml
harness = "claude"
model = "sonnet"
effort = "medium"
cwd = "~/project-leads/repos/sprout"
```

**`definitions/sprout-lead/AGENTS.md`:**

```markdown
You are `sprout-lead`. You look after the repository `sprout`.

When you start, run `callboard join sprout-lead`.

Hand self-contained tasks to spores with `slimemold dispatch --project sprout --task TASK --level LEVEL --brief brief.md`, choosing `low`, `mid` or `high`. Start each spore with `slimemold spore start --wait RECEIPT`, verify its result yourself, record acceptance with `slimemold spore accept`, send the spore the exact `slimemold spore finish` command, and end it with `slimemold spore close FINISH_RECEIPT`. Use `slimemold spore drop ATTEMPT --reason "WHY"` and `slimemold spore retire ATTEMPT` when a task must stop before finishing.
```

**`definitions/compost-lead/agent.toml`:**

```toml
harness = "claude"
model = "sonnet"
effort = "medium"
cwd = "~/project-leads/repos/compost"
```

**`definitions/compost-lead/AGENTS.md`:**

```markdown
You are `compost-lead`. You look after the repository `compost`.

When you start, run `callboard join compost-lead`.

Hand self-contained tasks to spores with `slimemold dispatch --project compost --task TASK --level LEVEL --brief brief.md`, choosing `low`, `mid` or `high`. Start each spore with `slimemold spore start --wait RECEIPT`, verify its result yourself, record acceptance with `slimemold spore accept`, send the spore the exact `slimemold spore finish` command, and end it with `slimemold spore close FINISH_RECEIPT`. Use `slimemold spore drop ATTEMPT --reason "WHY"` and `slimemold spore retire ATTEMPT` when a task must stop before finishing.
```

**`definitions/spores/AGENTS.md`:**

```markdown
You are a spore: you do one task, report it and are closed.

1. Run `callboard join HANDLE` with the handle you were given, then end your turn.
2. When the startup check arrives, run `slimemold spore answer ATTEMPT CHALLENGE`. If it prints
   `ready`, go on with step 3. Otherwise end your turn until you are told the check is done.
3. Do the task in your brief. For a code task, claim each pull request you open with
   `slimemold spore claim PR_URL`.
4. Send the agent that gave you the task your result on Callboard, then end your turn.
5. When it sends you a `slimemold spore finish` command, run it exactly as written, send the
   receipt it prints to that agent, and end your turn.

If something fails, tell that agent on Callboard what failed, then end your turn.
```

**`definitions/spores/profiles.toml`:**

```toml
[claude-low]
harness = "claude"
model = "haiku"
effort = "low"

[claude-mid]
harness = "claude"
model = "sonnet"
effort = "medium"

[claude-high]
harness = "claude"
model = "opus"
effort = "high"
```

**`definitions/spores/levels.toml`:**

```toml
[low]
anthropic = "claude-low"

[mid]
anthropic = "claude-mid"

[high]
anthropic = "claude-high"
```

Before running `slimemold sync` with this example, create the repository folders
`~/project-leads/repos/sprout` and `~/project-leads/repos/compost`, and set up Claude Code settings
(such as `claude/settings.json` from [Getting started](getting-started.md#4-copy-the-example)).

## Undo

- Stop any running spore through its lead before removing files (ask the lead to run
  `slimemold spore retire ATTEMPT`).
- `dispatch.sqlite3` under `~/.local/state/slimemold/clock/` keeps your history of requests,
  attempts and outcomes; leave it in place if you still run this fleet. To remove everything from
  the Getting started example, follow [step 10 of Getting started](getting-started.md#10-take-everything-away).
- If you copied `examples/project-leads/` into a separate folder, delete only the lead folders you
  added to `definitions/` and run `slimemold sync` to remove them from Bellhop's config. Keep
  repository folders that hold work.

## In full

### Dispatch, briefs and receipts

- **Brief size:** `brief.md` may contain up to 16,384 UTF-8 bytes (`brief exceeds 16384 UTF-8 bytes`
  otherwise).
- **Store:** `dispatch` writes into `dispatch.sqlite3` in the clock state directory (default
  `$XDG_STATE_HOME/slimemold/clock`, or `~/.local/state/slimemold/clock`). Pass `--state-dir DIR`
  for fixture stores.
- **Caller record:** each new dispatch saves its timestamp and the caller's agent program, model and
  reasoning effort from Bellhop and `hooklinesinker sessions --json` in `request_callers`. If
  Hooklinesinker is missing, slow or does not report the session, dispatch still succeeds with those
  fields `null`.
- **With `levels.toml` present:** new requests must use `--level`. Earlier requests made with
  `--profile` can still be repeated with `--profile` to recover their receipt.
- **Retrying a failed task:** one receipt starts at most one spore. Make sure the old spore has
  exited, then dispatch again under a new task key. The earlier attempt stays on record.
- **Rolling back past `levels.toml`:** an older build ignores `spores/levels.toml` and
  `request_choices`, reads the saved profile from `requests`, and can still start it with
  `--profile`.

### Startup, start notices and session retention

- **Deadline:** the first admitted attempt has five minutes to complete its startup handshake.
  OpenCode uses that original deadline throughout. Other spores get a short window to finish
  the challenge and answer after a late reliable join.
- **Without `--wait`:** `spore start RECEIPT` makes one observation and exits. Call it again while
  `state` is `waiting`. With `--wait`, a service that stays unreadable past the deadline usually
  gives exit `3` after a short grace window. OpenCode records a startup failure at its deadline.
- **Start notice:** when an attempt becomes `ready`, Slime Mold sends one keyed notice
  (`start-ATTEMPT`) through the verified native session route telling the spore to send its plan
  and begin (with the stored model ID and effort when present). If sending fails, `state` stays
  `ready` (exit `0`) and `detail` tells the lead to message the spore directly; retrying
  `spore start` helps only for transient read/reach errors, not after a Bellhop rejection.
- **Session retention:** for a managed Codex or Antigravity spore that has not ended, Slime Mold
  calls `hooklinesinker sessions retain <binding-id> --json` at `ready` so the idle record lasts
  past 24 hours. Claude, Pi and OpenCode receive no call. A failed or unsupported retain call
  never fails readiness. `detail` reports why, and rerunning `spore start` retries the retain call
  without resending a recorded start notice.
- **Spore role:** when preparing a spore's role, Slime Mold joins `agents_dir/AGENTS.md`,
  `agents_dir/APPROVAL.md` (if present), and `agents_dir/spores/AGENTS.md`, plus an assigned-checkout
  note and tool notes (for `browser` or `swift`) when sandboxed. Subfolder `AGENTS.md` files are not
  included.
- **Antigravity spores:** configured Antigravity diagnosis and code tasks use the same `dispatch`
  and `spore start` commands, but do not run `spore answer` or `spore claim` from inside the
  spore. See [origin-handoff.md](../origin-handoff.md).

<a id="opencode-workers"></a>

### OpenCode spores

OpenCode supports dispatch, verified startup, brief delivery, `spore claim`, `spore accept`
(`--merged` and `--diagnosed`), `spore drop`, `spore finish`, `spore close`, `spore retire`, and
failed-start leftover reporting and cleanup. Process ownership, caller checks, shutdown,
retirement, and exit verification handle both direct launches and staying `[injector]` chains
(such as `tmux -> sh -> opencode -> opencode`) and isolate concurrent sibling spores.

1. Set `launcher_file` in `config.toml` and add an existing OpenCode configuration directory to
   `launcher.toml`. Configure your model and allow the spore to run `slimemold spore answer`
   from its shell. Use a separate database to keep the spore sessions together.

   ```toml
   [opencode]
   home = "~/example/opencode"

   [opencode.env]
   OPENCODE_DB = "~/example/opencode/spores.db"
   ```

2. Install both plugins in that directory. Use the same Bellhop and Hooklinesinker installation
   as the dispatcher and a private Bellhop runtime directory with mode `0700`.

   ```sh
   OPENCODE_CONFIG_DIR="$HOME/example/opencode" hooklinesinker hooks install --agent opencode
   bellhop integration export opencode --to "$HOME/example/opencode/plugins" --json
   ```

   If you use Callboard autojoin, keep a skip rule for the spore directories so the dispatcher
   can claim the assigned handle. With `default_cwd = "~/example/work"`, add this to Callboard's
   configuration.

   ```toml
   [[autojoin.skip]]
   harnesses = ["opencode"]
   cwd_paths = ["~/example/work"]
   ```

3. Add a profile to `spores/profiles.toml` using your provider and model. Use `none` for the
   default effort or select a variant that the model supports.

   ```toml
   [open-spore]
   harness = "opencode"
   model = "example/model"
   effort = "none"
   ```

   If you use `spores/levels.toml`, add a level with the provider from `model`. Run
   `slimemold sync` to check the level and the configured home.

   ```toml
   [open]
   example = "open-spore"
   ```

4. From the lead's session, dispatch as usual and start with the returned receipt.

   ```sh
   slimemold dispatch --project garden --task check-input --level open --brief brief.md
   slimemold spore start --wait RECEIPT
   ```

   Use `--profile open-spore` in place of `--level open` if you have no levels file. Before
   starting several spores on a new shared database, initialize it once.

   ```sh
   OPENCODE_CONFIG_DIR="$HOME/example/opencode" \
     OPENCODE_DB="$HOME/example/opencode/spores.db" opencode session list --standalone
   ```

Slime Mold launches OpenCode in private tmux with a startup prompt. The first prompt makes the
root visible to Hooklinesinker. Slime Mold checks the assigned `ses_ATTEMPT` ID, the owning
server's PID and start time, and the working directory. It joins Callboard as `spore-ATTEMPT`
for that root and sends the challenge through Bellhop's `opencode-plugin` route.

The spore runs the exact `slimemold spore answer ATTEMPT CHALLENGE` command from the message.
The output includes the full `brief` at `ready` once Bellhop confirms delivery to that server
generation and Slime Mold verifies the answer from the bound root. If the answer prints
`waiting`, the spore ends its turn and repeats the same command after the keyed start notice.
With a queued message, missing root or silent spore, `spore start --wait` ends at the original
deadline with `failed`. A conflicting identity or a wrong reply from the bound root fails the
attempt. The brief stays in the dispatch store throughout startup.

Once ready, the spore runs `slimemold spore claim` and `slimemold spore finish` from its own
session; Slime Mold verifies the calling process belongs to the pinned OpenCode spore (including
behind a staying `[injector]`). The lead closes a finished spore with `slimemold spore close
FINISH_RECEIPT`, or retires a live ready or failed-start attempt with `slimemold spore retire
ATTEMPT_ID`, sending guarded quit input only to the pinned private terminal (`Ctrl-D` when idle
with an empty prompt and zero subagents, or `Ctrl-C` twice for a failed start) and verifying all
pinned processes exit. Unretired failed-start OpenCode terminals appear in leftover/health checks
until retired and verified exited.

Before rolling back, finish using the OpenCode sessions and remove their profiles and level
entries. Additive optional `attempt_opencode*` tables keep `user_version` at `1`, so earlier
builds ignore them while continuing to read and write existing harnesses and earlier records.
Keep the store and use a new task key for any replacement spore.

### Pull request claims

- `slimemold spore claim https://github.com/owner/repo/pull/N` binds the pull request to the
  calling attempt in `dispatch.sqlite3`. URLs are canonicalized to lower-case repository names with
  no trailing slash.
- Before a first claim, GitHub must confirm that the configured `dev` account opened the pull
  request at or after the attempt's earliest recorded launcher start. The repository must match the
  task's project in `poll.toml`, and duplicate repository names across owners are rejected.
- If GitHub has no such pull request, the command fails with
  `GitHub found no pull request owner/repo#N`.
- Repeating an identical claim prints `already-claimed`. No new claim is accepted after `finish`,
  `drop` or `retire`.
- A successor attempt can take over a pull request held by an earlier attempt when the earlier holder
  has no acceptance, has no non-dropped or conflicting finish record, and either has a non-failed
  retirement request (failed-start retirements do not count) or has a drop decision (before
  finishing, or after a verified dropped finish matching that decision). An active or silently
  exited holder without a retirement or drop is refused, naming the attempt ID and the
  retire-or-drop remedy.
- For a transferred pull request, GitHub still checks author (and `OPEN` or `MERGED` state when
  checked), while skipping the successor's start-time check because the earlier holder already
  established it. Fresh pull requests in the same Antigravity claim report still have to pass the
  successor's start-time check.
- On a repository with a `lead`, the successor must belong to the current `lead` in `poll.toml`
  (even if the earlier holder was dispatched under a previous lead). On a shared repository (where
  `owners` is set and `lead` is not), takeover is allowed when `claims.json` has no holder or holds
  the successor's lead, and refused if another agent holds it.
- For storage, trigger, transfer-history and rollback internals, see
  [Dispatch snapshots](../dispatch-health.md#reading-dispatch-attempts-for-health).
- For shared repositories (where `owners` is set in `poll.toml` and `lead` is not), `spore claim`
  also records the dispatching lead in `claims.json`. If interrupted, the spore can retry or the
  lead can run `slimemold pr claim <url>` (using both `--config` and `--state-dir` to write
  `claims.json`), which also allows claiming after a transferable retired or dropped attempt. On a
  repository with a `lead`, `slimemold pr claim` refuses the lead and lets only a spore
  claim the pull request.
- There is no command to unclaim a pull request. Manual repair on a shared repository must update
  both `dispatch.sqlite3` and `claims.json`.
- For Antigravity spores, the lead runs `slimemold spore claim --attempt ATTEMPT`. When it reports
  `busy`, repeat the same command once the spore is idle. See the [configured code task](../origin-handoff.md#configured-code-task).

### Ending, closing and automatic cleanup

- **Drop limits and precedence:** `--reason` accepts up to 16 KiB of UTF-8. Repeating `drop` with
  the exact same reason returns the same decision ID; a different reason, unbound caller, different
  lead, unknown attempt, or finished attempt is refused. A drop recorded before finish takes
  precedence over finish.
- **Accept limits:** diagnosis fields together may contain up to 16,384 UTF-8 bytes. Repeating the
  identical acceptance returns its original timestamp (even when GitHub is offline for `--merged`).
  A task with a claimed PR requires `--merged` or a drop; acceptance closes further PR claims.
- **Exact mismatch error:** `spore finish` checks every accepted key against the reported map.
  Mismatches print:
  `report does not match the task's completion evidence: <details>` naming each missing, extra or
  changed outcome or key (`accepted '...', reported '...'`).
- **Antigravity finish:** the lead runs `slimemold spore finish --attempt ATTEMPT`. When it reports
  `busy`, the reason includes the phase's last observation time when available. This also applies
  to `claim --attempt`. If the spore is already idle, send it one message asking for a one-line
  reply to record a fresh Stop. Run the same command once the spore is idle. See
  [busy spores](../origin-handoff.md#busy-spores).
- **Close states and diagnostics:** while `spore close` is `requested`, both `spore close` and
  `spore retire` read Hooklinesinker once and print one line on stderr if there is no record, if a
  report has problems or cannot be read, or (for Claude, Pi and OpenCode) what it is waiting on
  (active turn, running subagents, background tasks, scheduled wakeups, non-empty prompt or idle
  wait).
- **Claude close timing and `clock-nudge`:** the Claude host waits for a `Stop` event confirming no
  background tasks or scheduled wakeups remain, followed by `idle_prompt` (usually about 60 seconds
  later; intervening activity, including `SessionEnd`, invalidates earlier `Stop` evidence). If a
  finished Claude close stays `requested` across clock runs for ten minutes
  (`attempt_close_nudges.first_seen_at`, key `close-<finish_receipt>`), `clock-nudge` sends one
  session-only Bellhop message (`--from slimemold-clock`) asking it to do nothing and end its turn
  so a fresh `Stop` and `idle_prompt` arrive (up to three attempts after definite rejections).
- **Pi close:** the Pi adapter polls while idle and refuses in-process switches and forks for
  dispatched sessions so they cannot overlap receipt closure.
- **Antigravity close:** `spore close` and `spore retire` send `Ctrl-D` twice into the idle
  spore's terminal when the prompt is empty (dismissing an open quota-limit dialog with one
  guarded `Escape` first) and print `pending` or `exited`. See
  [origin-handoff.md](../origin-handoff.md#ending-a-configured-spore).
- **OpenCode close:** `spore close` sends `Ctrl-D` once into the spore's guarded private tmux
  terminal when the prompt is empty and Hooklinesinker reports idle with zero subagents, matching
  the pinned socket, terminal, pane, and server generation (including behind a staying
  `[injector]`). It verifies all pinned processes exit and records `exited_at`; pending closes are
  rechecked on each `slimemold tick --apply`.
- **Automatic sandboxed checkout cleanup:** for a finished, accepted sandboxed spore whose
  `spore close` returned `requested`, `accepted` or `pending`, each `slimemold tick --apply`
  checks whether all pinned processes are gone and runs the same checkout verification and removal.
  Dropped spores, failed starts and running spores keep their folders. If a check refuses (for
  example unpushed commits or uncommitted changes), it logs `spore-checkout-cleanup` with
  `status: "retained"` once per attempt (recorded in `attempt_checkout_cleanups`, after three tries
  for transient origin-clone errors or full-budget timeouts). Cleanup runs under a single-sweep lock
  and a 30-second budget per tick. A manual `spore close` can still remove the folder once the cause
  is fixed.

### Retiring and failed-start retirement

- `slimemold spore retire ATTEMPT_ID` records a retirement request for a ready, pinned Codex, Pi,
  Claude or OpenCode attempt (or configured Antigravity attempt), or ends an unpinned failed
  Codex, Pi or Claude start (or a failed Codex start without an assigned thread) with no joined
  session and recorded processes, and blocks new `finish`, `claim`, `accept` and `drop` records.
  Repeating the command recovers the same receipt and state.
- **States:** `requested` (saved, no ack or verified exit), `accepted` (graceful close queued),
  `exited` (every recorded process generation verified gone). `queued: false` means no
  acknowledgment was saved (so the exit is not attributed to a host/adapter close request).
- **Failed-start retirement:** pinned Pi and Claude launches assign native session UUIDs before
  startup, so their adapters can retire a failed start even if it never joined Callboard. When a
  Codex, Pi or Claude start fails without a pinned launch, or a failed Codex start has no assigned
  thread, and no session has joined, `retire` first closes the verified private terminal pane with
  `kill-pane` inside a guarded `if-shell` (matching socket, server PID, start time, UID, single
  session/window/pane, pane parent and recorded wrappers, without typing any key) and then falls
  back to `SIGTERM` only to verified recorded processes (`attempt_processes`,
  `attempt_sandbox_wrappers`, `attempt_roots`), rechecking identity immediately before each signal
  and never escalating to `SIGKILL`. If identity is uncertain or a private terminal check conflicts
  before closing the pane, nothing is ended and the command fails. If confirmation fails after the
  close was sent (including a timeout or socket change), no `SIGTERM` follows; whether the pane
  closed is uncertain, and the next `retire` records the exit once a fresh snapshot shows all
  recorded processes gone. If an unpinned failed
  start (or a failed Codex start) has a joined session, `retire` refuses to end running processes
  and records the exit only once they are gone. Unpinned verified exits are stored in
  `attempt_unpinned_retirements` (keeping `user_version` at `1` so earlier versions keep reading
  snapshots and cleanup records for other attempts). For OpenCode, retirement sends `Ctrl-C` twice
  into the guarded private terminal matching the pinned generation and verifies exit; an unretired
  failed-start OpenCode terminal stays reported as `unbound` in leftover checks until exited. The
  inventory preserves `readiness: failed` and reports `failed_start_retirement`, and
  `spore list --json` sets `exited_at` once exit is verified.
- **Host version requirement:** for ready attempts (and pinned failed Pi/Claude starts), the running
  Codex/Claude host or Pi adapter must support retirement at launch. An older session leaves `retire`
  at `requested`.
- **Shared-repo `claims.json` recovery:** if a claim committed to `dispatch.sqlite3` before being
  saved to `claims.json`, the poll recovers the dispatching lead for failed checks, conflicts and
  change requests on the retired attempt (reporting `claims-ambiguous` or `dispatch-unread` if
  evidence is unclear).
- **Trust boundary:** `retire` checks the lead against the two SQLite stores under `XDG_STATE_HOME`.
  It is a CLI ownership check, not isolation against software running as the launcher user.
- **Removing a retired checkout after saving amended or rebased work:** once `spore retire` reports
  `state: "exited"`, a sandboxed checkout with older unpushed commits left only in its reflogs
  (`logs/HEAD` or `logs/refs/*`) is retained by default. Pass `--saved-commit COMMIT` with the full
  lower-case commit ID on the origin that holds the saved work:

  ```sh
  slimemold spore retire ATTEMPT_ID --saved-commit 0123456789abcdef0123456789abcdef01234567
  ```

  Slime Mold requires the dispatching lead and a verified exit with no running processes of the
  attempt, confirms `COMMIT` is a reachable commit object on the checkout's origin, and stops
  requiring older reflog entries for that run. Nothing extra is stored; if the checkout is kept,
  fix the reported condition and repeat the command with `--saved-commit COMMIT`. A checkout is
  still kept if `HEAD` or any local ref is not on the origin, if a stash (`refs/stash` or
  `logs/refs/stash`), Git operation in progress, staged or uncommitted change, non-ignored untracked
  file, or submodule exists, or if any process of the attempt is still running. `spore close` and
  `retire` without `--saved-commit` are unchanged.

<a id="idle-and-silent-worker-notices"></a>

### Idle and silent spore notices

Enable both by creating `worker-idle.toml` beside `poll.toml`. An empty file uses both defaults:

```toml
idle_minutes = 15
silent_minutes = 60
```

- **`worker-idle`:** checks verified live spores with no claimed PR, finish, drop or retirement.
  Hooklinesinker must report the session running and `idle` with zero subagents, starting at
  `observedAt`. If `activity.problem` is reported, the DM includes it. State lives in
  `poll-worker-idle.json`.
- **`worker-silent`:** checks verified live spores (including those with claimed PRs) and
  recipient-listed permanent agents (not `away`, not in a restart slot, not side sessions) whose
  Hooklinesinker report has `subagents: 0` and either `working`, or `idle` with
  `activity.problem` equal to `rate_limit` or `error`. Silence starts at the later of `observedAt`
  and the `lstat` mtime of `session.transcriptPath`. After `silent_minutes`, it sends one keyed
  Bellhop wake (`--session-only --urgency idle`), skipping subscriptions at `full_until` or 100%,
  at most one wake per subscription per round. If no activity follows past two minutes, a spore's
  lead gets a `worker-silent` DM 15 minutes later (permanent agents log `worker-wake-no-effect`).
  State lives in `poll-worker-silent.json`.
- **Permission prompts:** a spore in phase `permission` triggers one `worker-silent`
  DM to its lead after 15 minutes regardless of `silent_minutes`, with no wake.
- **Stalled subagents:** a spore with `subagents > 0` triggers a `worker-silent` DM if
  no `*.jsonl` file under `<transcript path without .jsonl>/subagents/` changed for
  `silent_minutes` (Claude Code only; other agent programs count as active while `subagents > 0`).
- **What it cannot see:** agent programs without subagent tracking report `subagents: 0`, and long quiet
  commands can look silent. Unreadable evidence sends nothing.
- Preview with `slimemold poll` (shows `worker-silent-wake` and `worker-silent` without sending).
  Before rolling back to a build without `silent_minutes`, remove an explicit `silent_minutes` line
  from `worker-idle.toml`.

### Listing dispatches (`spore list --json`)

Read-only; prints `{"schema_version": 1, "dispatches": [...]}` (or an empty list if
`dispatch.sqlite3` does not exist). Brief text, challenges, tokens and PIDs are omitted.

Each entry has `project`, `task`, `receipt`, `attempt`, `session`, `caller`
(`agent`, `harness`, `model`, `effort`), `profile`, optional level choice (`level`, `subscription`,
`priority`, `reason`), `worker` (`harness`, `model`, `effort`), timestamps (`dispatched_at`,
`started_at`, `accepted_at`, `exited_at`), `outcome` and `pulls`.

| Outcome | Meaning in `dispatch.sqlite3` |
| --- | --- |
| `waiting` | request recorded, no row in `attempts` |
| `starting` | attempt exists; readiness neither verified nor failed, no end recorded |
| `ready` | startup check verified; no acceptance, drop or retirement recorded (does not verify the process is still alive) |
| `merged` | acceptance recorded with outcome `merged` |
| `diagnosed` | acceptance recorded with outcome `diagnosed` |
| `dropped` | drop decision recorded in `attempt_drops` |
| `failed` | startup failure recorded |
| `retired` | retirement recorded without acceptance, drop or startup failure |

> [!NOTE]
> `exited_at` is the Unix time when Slime Mold verified the spore had ended. For Claude, Codex, Pi
> and OpenCode, each `slimemold tick --apply` checks pending closes (and OpenCode `spore close` and
> `spore retire`, as well as `spore retire` for unpinned failed starts and failed Codex starts
> without an assigned thread or joined session, also record `exited_at` immediately once all
> recorded processes exit).
> The field stays `null` while any of the spore's original processes are still running. The check can
> come several minutes after the spore ends. If the process list is unavailable, the next tick tries
> again. For older requests without a recorded request time, the clock records the verified exit and
> leaves `exited_at` as `null`.

### Model benchmarks (`models` and `models refresh`)

- `slimemold models [--json] [--config FILE] [--state-dir DIR]` reads local config and
  `<state-dir>/models.json` (default state dir: `$XDG_STATE_HOME/slimemold/clock`). `--json` outputs
  `schema_version` `1`.
- `slimemold models refresh [--state-dir DIR] [--scheduled]` reads `ARTIFICIAL_ANALYSIS_KEY` from
  the environment and pulls all pages from
  `https://artificialanalysis.ai/api/v2/language/models/free` with the key in `x-api-key` (one pull
  per run, no retry loop; HTTP 429 stops immediately; 90-second total deadline). It does not accept
  `--json` or `--config`.
- **Without `ARTIFICIAL_ANALYSIS_KEY`:** exits `0` without writing anything (printing
  `Models refresh is off: ARTIFICIAL_ANALYSIS_KEY is not set.` unless `--scheduled` is set).
- **Status values:** `"off"` before any `models.json` exists; `"unread"` after a keyed attempt
  before a first complete pull succeeds; `"ok"` once a complete pull succeeds. A later failed fetch
  keeps the previous snapshot and records one sentence in `problem`.
- **Scheduled failure exit code:** with `--scheduled`, a failed fetch recorded as `problem` exits
  `0`; without `--scheduled`, it exits `1`. The job fails only when it cannot record the result
  (for example an unreadable `models.json`) or when the injector or time limit stops it. Another
  concurrent refresh exits `1` (`0` with `--scheduled`).
- **Daily clock service refresh:** add this to `clock-service.toml` (the lane exists only when the
  table is present and names `ARTIFICIAL_ANALYSIS_KEY`):

  ```toml
  [jobs.models]
  optional_secrets = ["ARTIFICIAL_ANALYSIS_KEY"]
  ```

  - *Timing:* runs when the last good fetch (`fetched_at` in `models.json`, including manual
    refreshes) is at least `interval_secs` old (default `86400`), or there was none. Restarting the
    clock does not trigger a fetch. After any attempt, it waits two hours (or `interval_secs` if
    shorter), also across restarts, tracked by the modification time of `models.lock`.
  - *Source limit:* 100 requests per 24 hours (about five per fetch). With the two-hour wait, a day
    of failing fetches stays at about 60; keep `interval_secs` at two hours or more.
  - *Missing key or pause:* with the key in `optional_secrets`, a missing key exits `ok` without a
    log line and retries every two hours (fetching within two hours after the key is added). In
    `required_secrets`, a missing key fails the run. With `--as-clock`, the lane does not run while
    paused.
  - *Existing `[[timed_jobs]]`:* remove any `[[timed_jobs]]` entry that runs `models refresh` when
    adding `[jobs.models]` so both do not fetch. An entry named `models` cannot stand beside this
    table.

- **Matching and `beaten_by`:** profiles appear in `profiles.toml` order, one row per level
  assignment (or one row with `level` and `provider` `null` when unassigned). Model names are
  stripped of their subscription prefix and matched after spelling normalization; ambiguous or
  unmatched models show `null` (`no value`). `beaten_by` names the highest-scoring model by the same
  creator (not subscription name) that scores strictly higher at a strictly lower benchmark cost per
  task; it is `null` (`-`) when the profile is on no level, no such model exists, or a value is
  missing.
- **Attribution:** [Artificial Analysis](https://artificialanalysis.ai) (internal use only with
  attribution). Costs are API prices of a benchmark task, not subscription costs.

### Commands and exit codes

| Command | Typical exits | Notes |
| --- | --- | --- |
| `slimemold dispatch --project P --task T (--level L \| --profile N) [--priority normal\|high] --brief FILE [--state-dir DIR]` | `0` recorded, `1` refused/error, `3` deferred (all out/full or at `slow`/`stop`) | writes `dispatch.sqlite3` |
| `slimemold spore start [--wait] RECEIPT` | `0` `ready`, `waiting` (without `--wait`), or `paused`; `1` `failed`, `unavailable`, or unread without `--wait`; `3` unread past grace with `--wait` | holds leave attempt retryable |
| `slimemold spore answer ATTEMPT CHALLENGE` | `0` answered (`waiting` or `ready`), nonzero invalid/failed | run from spore session |
| `slimemold spore claim URL` (or `--attempt ATTEMPT [--retry CHALLENGE]`) | `0` `claimed`, `already-claimed` or `waiting`, `1` refused/error, `3` `busy` | code tasks |
| `slimemold spore accept ATTEMPT (--merged URL \| --diagnosed ID RESULT SOURCE)` | `0` recorded/replayed, nonzero refused | lead bound session |
| `slimemold spore finish (--dropped DECISION \| --diagnosed ID RESULT \| --merged URL SHA) --summary TEXT` (or `--attempt ATTEMPT [--retry CHALLENGE]`) | `0` receipt printed or `waiting`, `1` mismatch/refused, `3` `busy` | spore session (first form) or Antigravity lead (second form) |
| `slimemold spore drop ATTEMPT --reason TEXT` | `0` decision ID printed, nonzero refused | lead bound session |
| `slimemold spore close FINISH_RECEIPT` | `0` state printed, nonzero refused | lead bound session |
| `slimemold spore retire ATTEMPT_ID [--saved-commit COMMIT]` | `0` state printed, nonzero refused/error | lead bound session |
| `slimemold spore list [--json] [--state-dir DIR]` | `0` | read-only |
| `slimemold models [--json] [--config FILE] [--state-dir DIR]` | `0` | read-only |
| `slimemold models refresh [--state-dir DIR] [--scheduled]` | `0` ok/no key (or failed with `--scheduled`), `1` failed/busy | needs `ARTIFICIAL_ANALYSIS_KEY` |

## Where to go next

- [Sandboxes and private projects](sandboxes-and-private-projects.md): confine spores
  with `nono` and restrict which projects a model may see.
- [Secrets](secrets.md): inject credentials and narrow which secrets a `nono` spore receives.
- [All guides](README.md): the complete list of user guides.
- [Commands](commands.md#spore), [Commands](commands.md#models) and
  [Configuration files](configuration-files.md#sporesprofilestoml): complete lookup entries.
