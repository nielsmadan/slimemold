# Slime Mold

Run a fleet of coding agents on one machine: long-lived agents with their own memory, a task queue, messaging between agents, and limits and recovery so the fleet can work while nobody watches.

## Scope and goal

Slime Mold is the code that wires separate tools into a working fleet. Each of those tools does one job and is usable on its own; this repo connects them and adds what a fleet needs on top: rendering agent definitions into launch entries, a built-in scheduler clock supervisor (`slimemold clock`) that runs ticks, nudges, polls, resource sampling, and waiting-list refresh, and a deploy watchdog with a kill switch.

**Long-term goal:** someone can install Slime Mold on their own machine and have a working fleet within a few hours. It isn't there yet. It runs on one Mac, version 0.x, and parts still assume that machine: the watchdog's example config and install steps, and the site wrappers and service setup it relies on, which live outside this repo.

**In this repo:** the `slimemold` CLI (version installation and rollback, sync, launcher, and the clock service and scheduler), the standalone installer folder [`src/slimemold/install/`](../src/slimemold/install/), the watchdog in [`watchdog/`](../watchdog/), and the [health contract](health-contract.md) between them.

**Not in this repo:**

- **Your agents.** What each agent is (instructions, model, schedule) and what the long-lived agents remember belong in your own repos, kept private if they say anything about you or your work. `sync` reads a local checkout of the definitions.
- **The tools it builds on:** the harness CLIs (Claude Code, Codex, Pi), [bellhop](https://github.com/nielsmadan/bellhop) to start agents and deliver messages into their sessions, and [callboard](https://github.com/nielsmadan/callboard) for messages between agents.
- **Machine setup:** users, privileges, actual paths, local tool inventory, and the file that [the launcher](#the-launcher) reads. The sections below say what each command expects you to supply.
- **Anything private.** No hostnames, personal paths, account names or client details; examples use made-up names.

## Installing and updating

Slime Mold installs and rolls back its own versions using Python 3.13+ (plus `git` for commits on `main`). The standalone, stdlib-only folder `src/slimemold/install/` runs directly with `python3 -I -B` from an unpacked release archive or a pinned standalone copy, without an existing install:

```sh
python3 -I -B slimemold-0.6.1/src/slimemold/install --prefix /example/prefix install -- 0.6.1
```

Once installed, manage versions with `slimemold self` (`install`, `restore`, `activate`, `rollback`, `status`) — or run a pinned standalone copy or `previous/bin/slimemold self` offline if `current` is missing or broken. Fixed options (`--versions-dir`, `--bin-dir` or `--prefix`, `--python`, `--build-requirements`, `--complete-marker`, `--repo`) stay before `--` and cannot be overridden by caller operands (`<version-or-commit>` and `--keep=<version>`) after `--`. An existing `<bin-dir>/slimemold` symlink is atomically taken over to point through `current` (non-symlinks are refused). Release installs verify wheel and sdist SHA-256 digests (`SHA256SUMS` and release metadata) using compiled-in system TLS trust roots without environment proxies; commits on `main` verify `origin/main` ancestry and build via `git archive` (`export-subst`) with hash-pinned build requirements; both `install` and `restore` statically verify the installed command, distribution metadata, and (for `main`) full archive revision without starting or importing the installed program. See [docs/install.md](install.md) for the full contract, layout, retention, recovery, and limitations.

## Sync agent definitions

`slimemold sync` reads a local definitions checkout and renders launch entries for bellhop. It does not start a session. Put the machine-specific paths in `$XDG_CONFIG_HOME/slimemold/config.toml` (default: `~/.config/slimemold/config.toml`), or pass `sync --config FILE`:

```toml
agents_dir = "~/example/definitions"
prompt_dir = "~/example/prompts"
launcher_file = "~/.config/slimemold/launcher.toml"
bellhop_config = "~/.config/bellhop/config.toml"
default_cwd = "~/example/work"

[homes]
claude = "~/example/harness/claude"
codex = "~/example/harness/codex"
pi = "~/example/harness/pi"
antigravity = "~/example/harness/antigravity"
```

Paths in this config can also be relative to its directory. A leading `~` or `~/` expands to the account's home directory from the system user database when `HOME` matches `ANTIGRAVITY_HOME`, and to `HOME` otherwise. Use a private directory for generated prompts. Point `bellhop_config` at the config the intended bellhop instance reads.

A directory containing `agent.toml` defines one agent. Its basename must be unique. Set `harness`, `model` (including the provider for Pi), and `effort`. Optional fields are `cwd`, `restart` (daily, local 24-hour `HH:MM`), `restart_only_idle` (boolean, default `false`; needs `restart`), `keepalive` (boolean, default `false`), `wake` (daily, local 24-hour `HH:MM`), `wake_days` (limits `wake` to these days), and [`strength`](#when-a-provider-runs-out), a row of `strengths.toml`. Each `AGENTS.md` from the checkout root down to that directory contributes a layer to the prompt. If `agents_dir` itself holds `APPROVAL.md`, it is a layer directly after that directory's `AGENTS.md`, for every agent and every dispatched worker, so that the rules on approval can be a file with its own owner. It must be a regular file: a symlink or a directory of that name is refused. A file of that name anywhere else, including a repository root above `agents_dir`, is not read. A Slime Mold build without this support renders every prompt without the file and says nothing, so check the prompts after rolling back to an earlier one. An older build refuses a definition or `strengths.toml` row with `harness = "antigravity"` and refuses `homes.antigravity`: remove them before rolling back. For a permanent Antigravity agent, the launcher writes a private `.gemini/config/agents/<name>.md` file with `tools: [read_file, edit_file, write_file, run_command, search_web, schedule, send_message, manage_task, generate_image, define_subagent, invoke_subagent, manage_subagents]` (verified with `agy` 1.6.2; an unknown tool name such as `swarm` makes the start hang). `slimemold exit` does not end an agent while one of its subagents or background commands still works; wait for it, or ask again afterwards.

Each launch entry calls `slimemold launch --config LAUNCHER_FILE <harness> MODEL EFFORT PROMPT_FILE`, so the [launcher file](#the-launcher) named by `launcher_file` is all that a start needs. The entry names the `slimemold` executable by the path you ran `sync` with, else the one on `PATH`, else the one of the running installation. `sync` takes only the `slimemold` of an installed Slime Mold that has the `launch` command (a package inside its own runtime, as `slimemold self install` or a wheel puts it; releases up to 0.6.2 lack the command, and a script of your own that calls `slimemold` does not count). It skips a path that does not qualify, such as a checkout's `.venv` with an editable install, and writes nothing if none does. Links in that path stay as they are, so an entry that goes through a link follows the next deploy. `sync` records the path, and the clock and `slimemold provider` reuse it when they move agents to another provider. Set `program` to choose the path yourself, for example when something runs `sync` by a versioned path; `sync` refuses a `program` that is not installed:

```toml
program = "/opt/example/bin/slimemold"
```

If you have start programs of your own, set `wrapper_dir` to their folder: each entry then calls `fleet-<harness> MODEL EFFORT PROMPT_FILE` from it, also when `launcher_file` is set. The config needs at least one of the two. For Codex's server command an additional `app-server` argument follows the prompt file. Prepare the working directories separately. Resync replaces only the marked block of bellhop entries; keep hand-written entries outside it. Removing a definition removes its entry, and the next sync moves the prompt file it wrote for that agent out of the way: the regular file `<agent>.md` directly in `prompt_dir` named by a replaced entry goes to a new folder of its own, `gone/<agent>-<UTC timestamp>/` inside `prompt_dir` (mode 0700). The move is one rename, so it takes the latest content and overwrites nothing; a file that could not move stays where it is and sync names it; a symbolic link or any other file in the folder stays. Sync refuses output destinations whose resolved paths match after Unicode NFD normalization and case folding (including through links in existing parent directories) before writing any output; on case-sensitive filesystems this also refuses names or parent directories that differ only in case, normalization, or case folding. Different mounts, bind mounts, or macOS firmlinks of the same directory may not be recognized as aliases; use one path for all sync outputs. If the check cannot compare destinations, sync reports their paths and stops.

### Installing clock rules

To install reviewed routing data, put regular files in `rules/` at the root of the Git repository containing `agents_dir`. The accepted set is `alerts.toml`, `alert-copies.toml`, `attached-idle.toml`, `cleanup.toml`, `digest.toml`, `leftover-alerts.toml`, `leftover-coverage-alerts.toml`, `pace.toml`, `poll.toml`, `ready-tasks.toml`, `recipients.toml`, `red-reminders.toml`, `resources.toml`, `reviewed-merges.toml`, `stale-pulls.toml`, `stalled-tasks.toml`, `standards.toml`, `tasks.toml`, `updates.toml`, `usage.toml`, `waiting.toml`, `work.toml` and `worker-idle.toml`, each with the keys described under [Alerts](#alerts), [Copies for agents](#copies-for-agents), [Ending idle side sessions and forks](#ending-idle-side-sessions-and-forks), [Cleanup](#cleanup), [Daily digest](#daily-digest), [Leftover sessions](#leftover-sessions), [Leftover-session coverage](#leftover-session-coverage), [Subscription pacing](#subscription-pacing), [GitHub poll](#github-poll), [Ready tasks](#ready-tasks), [The recipient list](#the-recipient-list), [Red reminders](#red-reminders), [Machine resources](#machine-resources), [Reviewed merge summaries](#reviewed-merge-summaries), [Stale pull requests](#stale-pull-requests), [Stalled tasks](#stalled-tasks), [Project standards](#project-standards), [Waiting tasks](#waiting-tasks), [Dependency updates](#dependency-updates), [Daily token usage](#daily-token-usage), [What waits for the maintainer](#what-waits-for-the-maintainer), [Task source](#task-source) and [Idle workers](#idle-workers). Any other name, a directory or a symlink refuses the install. That includes `digest-tasks.toml` and `config.toml`, which stay hand-written; a `[tasks]` table in `digest.toml` replaces the first. `attached-idle.toml`, `cleanup.toml`, `digest.toml`, `pace.toml`, `ready-tasks.toml`, `standards.toml`, `tasks.toml`, `usage.toml` and `work.toml` are installed whole, their commands and paths included, so a commit that changes one changes what the clock runs and reads.

An installed rule is a link, so every accepted file’s clock reader follows a link while runtime state files keep rejecting symlinks.

Run `slimemold sync --rules-commit FULL_COMMIT_ID` on the machine with that commit already present. Use the complete hexadecimal commit ID. Sync reads the commit’s tree locally, so staging or changing files in the checkout cannot change the installed bytes. This command installs only rules. Run plain `slimemold sync` separately to render launch entries, prompts and the schedule. The commands can run in either order. Plain sync reports a skipped nonempty `rules/` directory and leaves the installed rules and manifest alone.

Sync checks the whole set with the clock’s own loaders before updating any output. It runs no command from a file, and does not check that the program it names exists. One invalid file refuses every file and writes nothing; the message starts with that file’s name. Every agent a file routes to, including a file kept because the commit no longer holds it, must appear in the [recipient list](#the-recipient-list), as it will stand after the install, and in the list of the administrator’s clock policy where it has one, which sync reads once per install. The agents are the keys and values of `[reviewers]` and each repository’s `lead`, `owners` and `merged` in `poll.toml`, `monitor` in `resources.toml`, `agents` in `alert-copies.toml`, and every value of `[recipients]` and `triage_recipient` in `tasks.toml`. GitHub logins (`dev`, `review`, `maintainer`, `bots`) and rooms (`room`, `alerts_room`) are not agents, and neither are the names under `[next]` or in `rate_limit_sessions` in `digest.toml` or `owner_field`, `extra_owners` and the other keys of `work.toml`, which receive nothing. A missing agent refuses the whole install with `<file>: <agent> missing from clock_recipients`, with ` in recipients.toml` added when that file is the list, or `<file>: <agent> missing from administrator allowlist`.

Sync adopts each hand-written file whose bytes match the commit. If any differ, or someone edited an installed file, sync names every such file in one refusal, one line per file (`<file>: unmanaged file differs`, `<file>: installed bytes differ from manifest`), and changes nothing. Review the differences and either restore the expected bytes or pass `--overwrite-rules` with the commit ID to take the repository versions. An edited file absent from the commit cannot be overwritten: restore its bytes, or delete it to switch it off (see below).

Sync prints one line per managed file:

| Line | Meaning |
|---|---|
| `<file>: installed, new` | the file did not exist before this run |
| `<file>: installed` | hand-written bytes adopted, or new bytes from the commit |
| `<file>: unchanged` | the commit holds the installed bytes |
| `<file>: kept (absent from commit)` | the commit no longer holds the file; its installed bytes stay |
| `<file>: forgotten (removed by hand, absent from commit)` | the file is gone, or its link no longer resolves, and the commit no longer holds it; it leaves the manifest |

Apart from [`recipients.toml`](#the-recipient-list), which only holds a list, and [`leftover-alerts.toml`](#leftover-sessions) and [`leftover-coverage-alerts.toml`](#leftover-session-coverage), which are separate boolean switches that enable their alerts only when `enabled = true`, each accepted file switches its feature on by existing: failed-run alerts, copies of fault alerts, ending idle side sessions and forks, cleanup (its daily start also needs `at`, and it deletes nothing until `mode = "apply"`), the daily digest, the poll, bot updates, red reminders, reviewed merge summaries, stale pull requests, stalled tasks, ready tasks, project standards, waiting tasks, subscription pacing, daily token usage, maintainer wait matching, the task source, idle-worker notices (an empty `worker-idle.toml` uses the 15-minute default) and the resource monitor’s wake. `leftover-alerts.toml` also needs `alerts.toml`, and `leftover-coverage-alerts.toml` also needs `leftover-alerts.toml` with `enabled = true`. The poll rounds for bot updates, red reminders, reviewed merge summaries, stale pull requests, stalled tasks, ready tasks, waiting tasks, maintainer wait matching and idle workers also need `poll.toml` (`waiting.toml` also needs `work.toml` to read blocked tasks, and `reviewed-merges.toml` also needs `digest.toml` to appear in the digest). To stop stalled-task reads in the digest as well, remove `stalled-tasks.toml`. A file reported `installed, new` has switched its feature on (for `leftover-alerts.toml` and `leftover-coverage-alerts.toml`, when `enabled = true`). Removing a file from the repository never switches a feature off, because sync deletes nothing. To switch one off, remove the file from the repository and delete it beside the sync config by hand (for example `rm ~/.config/slimemold/poll.toml`), in either order. The next pinned sync at a commit without the file reports it `forgotten`. While the commit still holds it, a pinned sync refuses with `<file>: managed file was removed by hand`; remove it from the repository too, or pass `--overwrite-rules` to reinstate it, which switches the feature back on.

The installed files live beside the selected sync config. For a service deployment, select the service account’s normal config. An alternate `--config` installs into that alternate directory. Each managed name becomes a stable relative link through `.slimemold-rules/current`. For example, read `alerts.toml` to see the active room and `.slimemold-rules/current/manifest.json` to see the selected commit and each file’s source commit and SHA-256. An edit through the link changes the active bytes and is detected on the next pinned sync.

Sync writes a private generation (directories mode 0700, files mode 0600, owned by the account running sync), then switches the complete set and its manifest with one atomic rename. A process killed before the switch leaves the old set visible; after the switch the whole new set is visible. The exceptions: a first install of `recipients.toml`, `cleanup.toml`, `pace.toml`, `standards.toml`, `usage.toml` or `work.toml`, with no such file there before, already shows the new bytes if it stops just before the switch, so that none is left as a dangling link. Run the same sync again, so that the manifest records the file. A clock run spanning a switch can read one file before it and another afterwards. Sync retains one generation for each new selected commit or repair, plus a snapshot when converting paths to links. Reinstalling the same commit with unchanged files adds none. An interrupted install can also leave an unused generation.

`slimemold spore claim` and `slimemold spore accept --merged` remember the device, inode and change time of the `poll.toml` they opened (`accept_merges.revision`) and compare that with the current `poll.toml` before saving. An installed `poll.toml` is a link through `.slimemold-rules/current`, and every switch to a new generation, including the snapshot taken while converting paths to links, makes it resolve to a new file. So a claim or acceptance spanning a switch fails once with `the poll configuration changed …` and writes nothing, even when the poll’s bytes did not change; running it again succeeds. Reinstalling the installed commit with unchanged files switches nothing, but a new commit always switches, even when every line reads `unchanged`. A hand-written `poll.toml` is not affected.

Deploy a build supporting a new rule **before** deploying the definitions change that adds it: an older build refuses the whole commit, unrelated changes in it included. To undo a routing change, sync a reviewed commit containing the previous bytes. Except for [a `poll.toml` with `ignored_status`](#leaving-one-commit-status-out), [`ignored_workflows`](#scheduled-manual-and-dynamic-workflows) or [`commit_emails`](#commit-identity-check), [an installed `tasks.toml`](#rolling-back-past-an-installed-taskstoml), [`work.toml`](#rolling-back-past-an-installed-worktoml), [`waiting.toml`, `reviewed-merges.toml`, `leftover-alerts.toml`, `leftover-coverage-alerts.toml` or `worker-idle.toml`](#rolling-back-past-installed-waitingtoml-reviewed-mergestoml-leftover-alertstoml-leftover-coverage-alertstoml-or-worker-idletoml), [`digest.toml`](#rolling-back-past-an-installed-digesttoml) or [`recipients.toml`](#rolling-back-past-an-installed-recipientstoml), rolling back the binary needs no rule-file preparation or cleanup: an older build follows the links and reads the installed files. Its own rules install refuses a commit holding a file it does not accept (`refused rules entry`) and a manifest listing one (`unknown managed files in manifest`), and changes nothing, so rules cannot be installed until rolled forward. Builds `a8bc52b` and `4d81f6c` accept the same set as this one except `alert-copies.toml`, `attached-idle.toml`, `cleanup.toml`, `digest.toml`, `leftover-alerts.toml`, `leftover-coverage-alerts.toml`, `pace.toml`, `ready-tasks.toml`, `recipients.toml`, `red-reminders.toml`, `reviewed-merges.toml`, `stale-pulls.toml`, `stalled-tasks.toml`, `tasks.toml`, `usage.toml`, `waiting.toml`, `work.toml` and `worker-idle.toml`; the rollback notes for [`alert-copies.toml`](#copies-for-agents), [`attached-idle.toml`](#ending-idle-side-sessions-and-forks), [`cleanup.toml`](#cleanup), [`recipients.toml`](#rolling-back-past-an-installed-recipientstoml), [`digest.toml`](#rolling-back-past-an-installed-digesttoml), [`pace.toml`](#subscription-pacing), [red reminders](#red-reminders), [stale pull requests](#stale-pull-requests), [stalled tasks](#stalled-tasks), [ready tasks](#ready-tasks), [`tasks.toml`](#rolling-back-past-an-installed-taskstoml), [`usage.toml`](#daily-token-usage), [`work.toml`](#rolling-back-past-an-installed-worktoml) and [`waiting.toml`, `reviewed-merges.toml`, `leftover-alerts.toml`, `leftover-coverage-alerts.toml` and `worker-idle.toml`](#rolling-back-past-installed-waitingtoml-reviewed-mergestoml-leftover-alertstoml-leftover-coverage-alertstoml-or-worker-idletoml) say what follows.

#### Rolling back past an installed `tasks.toml`

This applies to every rollback to a build from `df5468f` on that does not accept `rules/tasks.toml`, including one that a note elsewhere in this file says needs nothing removed. Such a build cannot read the installed link: each poll logs `tasks-unread` and announces no waiting task, while the rest of the poll carries on. From `513e6b8` on, such a build’s rules install also refuses any commit holding the file (`refused rules entry 'tasks.toml'`) and any manifest listing it (`unknown managed files in manifest`), both without changing anything.

So turn the file back into a hand-written one **before** rolling back, on the build that installed it. When [`recipients.toml`](#rolling-back-past-an-installed-recipientstoml) is installed too, use the one pass described there.

1. In the definitions repository, commit the removal of `rules/tasks.toml` and change nothing else under `rules/`.
2. Beside the sync config, keep a regular copy and remove the link: `cp tasks.toml tasks.toml.hand && rm tasks.toml`. The waiting-task round is off until step 4 and leaves its state alone.
3. Run `slimemold sync --rules-commit FULL_COMMIT_ID` with the commit from step 1. It must report `tasks.toml: forgotten (removed by hand, absent from commit)`.
4. `mv tasks.toml.hand tasks.toml`, then deploy the older build.

The bytes are the same, so nothing is announced again. If the older build is already running, `cp tasks.toml tasks.toml.hand && mv -f tasks.toml.hand tasks.toml` restores the waiting-task round. That build still cannot install rules, because the manifest lists the file; roll forward to install them again.

#### Rolling back past an installed `work.toml`

This applies to every rollback to a build that does not accept `rules/work.toml`, including one that a note elsewhere in this file says needs nothing removed. Such a build cannot read the installed link (`work.settings` opens it with `O_NOFOLLOW`): `slimemold work` reports `tasks` unreadable, the waiting-for-maintainer list keeps its previous tasks with a problem, the stalled-task poll errors for the round, and the digest omits stalled tasks. Its rules install also refuses any commit holding the file (`refused rules entry 'work.toml'`) and any manifest listing it (`unknown managed files in manifest`), both without changing anything.

So turn the file back into a hand-written one **before** rolling back, on the build that installed it. When [`recipients.toml`](#rolling-back-past-an-installed-recipientstoml) is installed too, use the one pass described there.

1. In the definitions repository, commit the removal of `rules/work.toml` and change nothing else under `rules/`.
2. Beside the sync config, keep a regular copy and remove the link: `cp work.toml work.toml.hand && rm work.toml`. The task source is off until step 4.
3. Run `slimemold sync --rules-commit FULL_COMMIT_ID` with the commit from step 1. It must report `work.toml: forgotten (removed by hand, absent from commit)`.
4. `mv work.toml.hand work.toml`, then deploy the older build.

If the older build is already running, `cp work.toml work.toml.hand && mv -f work.toml.hand work.toml` restores task reads. That build still cannot install rules, because the manifest lists the file; roll forward to install them again.

#### Rolling back past installed `waiting.toml`, `reviewed-merges.toml`, `leftover-alerts.toml`, `leftover-coverage-alerts.toml` or `worker-idle.toml`

This applies to every rollback to a build that does not accept these five files in `rules/`. An older build’s `waiting.names`, `leftover_alerts.enabled` (used for both leftover switches) and `poll_idle.settings` open their config with `O_NOFOLLOW` and fail with `ELOOP` (`OSError 62`) on an installed link (`reviewed_merges.load_label` already follows links). Its rules install also refuses any commit holding any of the five (`refused rules entry`) and any manifest listing one (`unknown managed files in manifest`), both without changing anything.

So turn each installed file back into a hand-written regular file **before** rolling back, on the build that installed it:

1. In the definitions repository, commit the removal of those files from `rules/` and change nothing else under `rules/`.
2. Beside the sync config, keep a regular copy of each installed file and remove its link: `cp <file> <file>.hand && rm <file>`. The corresponding feature is off until step 4.
3. Run `slimemold sync --rules-commit FULL_COMMIT_ID` with the commit from step 1. It must report `<file>: forgotten (removed by hand, absent from commit)` for each removed file.
4. `mv <file>.hand <file>` for each file, then deploy the older build.

The bytes are unchanged, so every older reader works as before. If the older build is already running, `cp <file> <file>.hand && mv -f <file>.hand <file>` restores the `O_NOFOLLOW` readers (`waiting.toml`, `leftover-alerts.toml`, `leftover-coverage-alerts.toml` and `worker-idle.toml`) immediately, while `reviewed-merges.toml` already reads through the link. That older build still cannot install rules while the manifest lists any of the five; roll forward to install rules again.

### The recipient list

The recipient list names the agents the clock may message and start by itself. A person’s [`attach` start](#starting-an-agent-to-attach-to-it) and [`cycle shutdown`](#bringing-the-fleet-down) can also reach configured agents outside this list, as described in their sections. To keep it in the definitions repository, [install it](#installing-clock-rules) as `rules/recipients.toml`, holding exactly this one key with at least one agent:

```toml
clock_recipients = ["example", "other"]
```

- While `recipients.toml` is beside the sync config, it alone is the list, and `clock_recipients` in the sync config is not read. Without the file, that key is the list.
- With a list in the administrator’s [clock policy](#scheduler), the clock may contact only the agents on both.
- The policy may leave its list out. The installed `recipients.toml` then decides alone, and service runs, cycle commands, [`restart`](#restarting-an-agent-now) and a person’s [`attach` start](#starting-an-agent-to-attach-to-it) need it: without the file they message and start nobody and fail, naming it, whatever the sync config says, and `selfcheck` fails `config_parses`. `sync` does not warn about that. Where this document speaks of the administrator’s list, such a policy adds no limit of its own.
- A list in the administrator’s policy is one that the account the clock runs as cannot rewrite. Without it, any process of that account can edit the installed file and so add agents, from the next run on and with no review. The review of the definitions repository covers what `sync` installs, not such an edit, which the next `sync --rules-commit` refuses to overwrite without `--overwrite-rules`.
- A file that is there but cannot be read as a list is damaged: unreadable or empty, holding anything else, a link that leads nowhere or somewhere else, or not a regular file. The sync config’s key is never used in its place. Service runs and cycle commands message and start nobody and fail, naming the file, and a person’s [`attach` start](#starting-an-agent-to-attach-to-it) is refused. Restore it with `sync --rules-commit FULL_COMMIT_ID --overwrite-rules`, after deleting it if it is a directory or a foreign link; that option also replaces any other rule file edited by hand. `selfcheck` fails `config_parses` meanwhile.
- A message that names `clock_recipients` means this list, limited by the administrator’s if there is one, wherever the list is kept.
- Sync checks the routed agents against the incoming list, so one commit can add an agent and route work to it. A list that drops a routed agent is refused and nothing is written. So is one that drops a `[nudge]` member: take the agent out of `members` first.
- After installing anything, sync warns on standard error when the sync config still has a list of its own, naming the agents on which the two differ; when a `[nudge]` member is not on the list; when an agent has a schedule in the `schedule_file` but is not on the list, so the clock will not start it; when that file could not be read or checked completely; and when the list file is damaged.
- A pinned sync also warns when an agent on the recipient list is defined under `agents_dir` in that commit but has no entry in the Bellhop config, so the clock cannot start it. Bring the checkout up to the commit and run plain `slimemold sync` to write the entry. Every agent an installed rule file routes to is on that list; hand-written rule files are not checked. An agent without a definition is not named, because the list may hold one that is only sent messages.

To move the list, commit it as `rules/recipients.toml`, run the pinned sync, check the agents its warning names, then delete `clock_recipients` from the sync config. Deleting the installed file hands the list back to that key, so put the key back first; under a policy without a list it stops the clock instead.

To keep the list only in the definitions repository, install the file, check `slimemold selfcheck`, then have the administrator remove `clock_recipients` from `/etc/slimemold/clock.toml` and keep `pause_marker` there. A policy with neither key is refused.

#### Rolling back past a policy without a list

A build that requires `clock_recipients` in `/etc/slimemold/clock.toml` refuses a policy without it: every service run fails, and `policy start-check` reports `unavailable`, so a launcher that asks it starts nothing. So **before** deploying such a build:

1. The administrator puts `clock_recipients` back into `/etc/slimemold/clock.toml`, naming the agents in `recipients.toml`. This build accepts it.
2. Run `slimemold tick --as-clock` to see that the clock still finds its list.
3. If the older build does not accept `rules/recipients.toml` either, now follow [the next steps](#rolling-back-past-an-installed-recipientstoml).
4. Deploy the older build, then run `slimemold policy start-check --json` and `slimemold tick --as-clock`.

If the older build is already running, step 1 lets its service runs start again only if it accepts `rules/recipients.toml`. One that does not reads the sync config’s `clock_recipients`, so also do steps 1 and 3 of the next section.

#### Rolling back past an installed `recipients.toml`

This applies to every rollback to a build that does not accept `rules/recipients.toml`, including one that a note elsewhere in this file says needs nothing removed. If the administrator’s policy has no list, first do steps 1 and 2 of [Rolling back past a policy without a list](#rolling-back-past-a-policy-without-a-list): every such build needs one. Such a build does not read the file: the sync config’s `clock_recipients` decides, so a key left behind, or none, changes who is messaged. Its rules install also refuses any commit holding the file (`refused rules entry 'recipients.toml'`) and any manifest listing it (`unknown managed files in manifest`), both without changing anything.

So move the list back **before** rolling back, on the build that installed it:

1. Copy the whole `clock_recipients` entry of `recipients.toml` into the sync config, in place of the key there, or else above its first `[table]` header.
2. In the definitions repository, commit the removal of `rules/recipients.toml` and change nothing else under `rules/`.
3. Delete the installed link: `rm recipients.toml` beside the sync config. The key now decides.
4. Run `slimemold sync --rules-commit FULL_COMMIT_ID` with the commit from step 2. It must report `recipients.toml: forgotten (removed by hand, absent from commit)`.
5. Run `slimemold tick --as-clock` to see that the clock still finds its list, then deploy the older build.

If the older build is already running, steps 1 and 3 make it follow the list. It cannot install rules, because the manifest lists the file; roll forward to install them again.

A build from before `tasks.toml`, `work.toml` or `digest.toml` could be installed refuses those too. When they are installed as well, move all of them back in one pass, on the build that installed them:

1. [Pause the clock](#service-pause), as step 1 of [the digest’s steps](#rolling-back-past-an-installed-digesttoml) says. If the administrator’s policy has no list, have it put back now, as step 1 of [Rolling back past a policy without a list](#rolling-back-past-a-policy-without-a-list) says.
2. Do step 1 above.
3. In one commit, remove `rules/recipients.toml`, `rules/digest.toml`, `rules/tasks.toml` and `rules/work.toml`, those of them that are installed, and change nothing else under `rules/`. It takes the place of the commit in each set of steps.
4. Beside the sync config, delete those links, keeping the copies the other sets of steps ask for: step 3 above, step 3 of the digest’s steps, step 2 of [the tasks steps](#rolling-back-past-an-installed-taskstoml) and step 2 of [the work steps](#rolling-back-past-an-installed-worktoml).
5. Run the pinned sync once. It must report each removed file `forgotten`.
6. Finish the digest’s steps 5 and 6, without running the tasks or work steps again, and move `tasks.toml.hand` and `work.toml.hand` back into place.
7. Deploy the older build, resume the clock and run `slimemold tick --as-clock` to see that it finds its list.

## Self-exit on macOS

In a named session, save your work before calling the no-argument **`slimemold.exit` tool in Codex**. In named Pi, Claude Code and Antigravity sessions, run `slimemold exit` as a standalone shell tool call. A [dispatched Codex worker](#ending-a-dispatched-task) reports completion and waits for the controller to close its launch. `requested` means the session's adapter has a shutdown request, not that the process is gone. If the command refuses, defer; don't send signals or type into a pane. The clock never runs this command for another session.

The caller must descend directly from a single live Bellhop binding (schema 3 or 4), optionally through system shells. The process start time must match. Inherited session IDs are ignored; the adapter socket is a discovery hint, not proof of ownership. Slime Mold checks its kernel-reported peer PID and matches the current native session ID. Missing adapters, stale or ambiguous bindings, and unknown schemas are refusals.

Adapters are opt-in at harness launch, not installed by `sync`:

- **Pi:** load the wheel's `slimemold/adapters/pi.ts` with `pi -e PATH`. Find it with `python -c 'from importlib.resources import files; print(files("slimemold") / "adapters/pi.ts")'` in the Slime Mold environment. Use the wheel's extension in place, or set `SLIMEMOLD_PYTHON` to the absolute Slime Mold interpreter at Pi startup if loading a source checkout or a copy. The extension independently checks the live binding with that interpreter before the call and again before `ctx.shutdown()`; it does not trust the shell's choice of executable.
- **Claude Code:** in the Slime Mold environment use `python -I -m slimemold.claude_host` in place of `claude`, followed by the usual arguments. It starts `claude` from the launcher's PATH and supplies its own `--settings` overlay. The supervisor receives native HTTP hook events on loopback and checks that the connecting socket belongs to the owned Claude process. The Bash tool's Unix socket only supplies receipts. A matching Bash result followed by a top-level `Stop` permits one `SIGTERM` to the owned child; if native hooks cannot connect, the request fails closed. Set other hooks in normal Claude settings, not a second `--settings` argument.
- **Codex:** use the Slime Mold environment's `python -I -m slimemold.codex_host` for **both** final Codex invocations: the app-server and its matching remote terminal. Preserve Bellhop's arguments. The server registers the native `slimemold.exit` tool for that launch. It drains its own server, then the paired terminal owner closes its own child. Other steward launches are untouched. See [setup, tool approval and verification](codex-restart.md).
- **Antigravity:** `slimemold exit` checks the caller's live Bellhop binding and writes a private 120-second request (`session`, `agy` PID, process start time, and receipt) under `$XDG_STATE_HOME/slimemold/antigravity-exit`. It refuses if Antigravity's terminal sandbox hides the process list, so permanent agents must run with the terminal sandbox off. A background command that is still running keeps the agent from exiting; end it first. Register `slimemold.antigravity_exit_hook` in `.gemini/config/hooks.json` for `PreInvocation` (records the `lastUserInput` digest on the post-request model call and cancels on `invocationNum == 0` or a changed input digest), `PreToolUse` (cancels if another tool call starts after `slimemold exit`), and `Stop` (schedules a brief 1-second check when `terminationReason == "NO_TOOL_CALL"` and `fullyIdle` is `true`, then re-verifies the request, process, and start time before removing the request and sending `SIGTERM` to that exact `agy` process):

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

When the fleet launcher supplies `SLIMEMOLD_LAUNCH_AGENT` and `SLIMEMOLD_LAUNCH_ID`, these adapters also write best-effort launch records in the clock state's `launches/` directory. Codex's server and terminal write separate files with the same launch ID. Each file holds the recorded member's PID and start time, its direct harness child if any, and, when known, a native session ID and the harness home. For a permanent agent, Codex's server records its first verified thread ID from Bellhop's live binding while it runs, or when the launch ends through the `slimemold.exit` tool. Because the Antigravity launcher executes `agy` in place and leaves no wrapper process behind, the scheduled `clock-nudge` job checks open permanent Antigravity records against the live process table; once the recorded `(pid, started_at)` is gone, it writes the observation time as `ended_at` together with `ended_at_observed: true` (ignored by older builds) and removes matching `.slimemold-antigravity-permanent-*` startup files in the configured Antigravity home without following symlinks. A recorded end refers to that member, not the whole launch. A missing file or end marker proves nothing. Older launchers work without the metadata. These records don't authorize named-session self-exit or affect scheduler decisions.

The launcher also sets `PRATFALL_RUN_LOG` for every agent, worker and job it starts, on each harness, to `child-runs/<agent>.<launch ID>.jsonl` in the clock's state directory. [Pratfall](https://github.com/nielsmadan/pratfall) appends one line of metadata there for each one-shot run started in that session, and creates the file with the first one. [Usage reports](#daily-token-usage) use it to count those runs for the session that started them. Forks and side sessions get no log. The variable cannot be set in the launcher file. A worker in a [sandbox](launcher.md) can only log its runs if its sandbox profile lets it write to `child-runs/`; otherwise Pratfall warns and the runs stay unowned.

Custom wrappers that know a Codex server is a permanent launch also supply `SLIMEMOLD_CODEX_PERMANENT=1` to its host, separately from the launch identity. Never set or inherit this marker from a caller, or set it for a worker. The host strips it before starting the native child.

[The launcher](#the-launcher) selects these adapters and supplies the launch identity.

## The launcher

One launcher starts a permanent agent or a dispatched worker on Claude Code, Codex, Pi, Antigravity or OpenCode. It asks the [clock policy](#service-pause) whether a start is allowed, has your secrets injected, builds the environment from named variables only, and executes the harness with its adapter. You supply one TOML file.

**Before the first start** you need two things. Install Slime Mold as a regular package in an environment of its own; an editable install, such as `uv sync` makes in a checkout, does not start anything. And have the administrator create the root-owned `/etc/slimemold/clock.toml` that [service ticks](#scheduler) use too, because the launcher asks it whether the clock is paused. This line is enough; its directory must exist, be owned by root and not be writable by others:

```toml
pause_marker = "/etc/slimemold/paused"
```

`slimemold policy start-check` tells you what the launcher will get as an answer.

**The file** is `~/.config/slimemold/launcher.toml`. [The commented example](launcher.example.toml) shows every key. It names the harness homes, the directories that go first on `PATH`, the command that injects secrets and the store it must read, the names of the required and optional secrets per harness, and fixed variables. It never holds a secret value. It must be a regular file with one hard link, and an unknown key is an error. The file and its folder must belong to you, to root or to the owner of the installed Slime Mold, and nobody else may write to them. To keep the agents of your account from changing how they start, let one of the other two own both, in a place your account cannot rename, and name the file with `--config`. Without an `[injector]` table the named secrets come from the caller's environment, so an installation without a secrets store works too. A worker that `slimemold dispatch` starts inherits no secrets, so secrets named for it must come from the `[injector]`.

Dispatched workers can start in a sandbox, each in a dedicated clone. Slime Mold brings one for
Claude Code and Pi that needs [nono](https://nono.sh), and takes any other sandbox command.
[Sandbox dispatched workers](launcher.md#sandbox-dispatched-workers)

Name the file as `launcher_file` at the top level of the sync config. Without `wrapper_dir` the key
is required, also for a file in the default place.
Fork and sandboxed worker starts always use this file. So do agents and all other workers, unless
the sync config sets `wrapper_dir`. [Fork a session](#fork-a-session)

```toml
launcher_file = "/opt/example/launcher.toml"
```

A build from before this key refuses the whole sync config with it, and with a [`[fork]` table](#attaching-to-a-copy-of-an-agent). So add either after deploying a build that knows it, and take both out before a rollback.

**Starting a harness by hand** goes through the same command that the launch entries use. `slimemold launch --help` prints its operands and starts nothing:

```sh
slimemold launch --config /opt/example/launcher.toml claude MODEL EFFORT PROMPT_FILE [harness arguments]
```

Without `--config` it reads `~/.config/slimemold/launcher.toml`. It restarts its Python isolated from the environment, so no wrapper has to do that.

**Wrappers of your own** are optional. They are the `fleet-claude`, `fleet-codex`, `fleet-pi`, `fleet-antigravity` and `fleet-opencode` programs in the sync config's `wrapper_dir`. Each passes on the arguments it gets:

```sh
#!/bin/sh
exec /path/to/slimemold/current/bin/python -I -m slimemold.launch claude "$@"
```

Put `--config FILE` before the harness name to use another file. `fleet-antigravity` must be a Python file, because the dispatcher runs it with `bootstrap_python`; name that same file as `launcher_source` in the [Antigravity settings](origin-handoff.md):

```python
#!/usr/bin/env python3
import os, sys

command = ("/path/to/slimemold/current/bin/python", "-I", "-m", "slimemold.launch", "antigravity")
os.execv(command[0], (*command, *sys.argv[1:]))
```

`current` may be a link that a deploy moves. The launcher resolves it once, and every later step of that start uses the version found then.

**What the harness gets:** the caller variables that the example lists, the ones you add under `pass`, your fixed variables, the harness homes, the launch identity, and the secrets named for that harness (a worker profile in nono can narrow them). `SSH_AUTH_SOCK` never passes, and the remote Codex UI gets no secret. An injector cannot replace `HOME`, `PATH`, the XDG directories, the terminal or the Bellhop directory. A secret value never appears in an argument, a message or the hold log.

**When it does not start:**

| Exit | Reason | Where it shows |
| --- | --- | --- |
| 75 | the clock is paused | one line in the hold log |
| 69 | the policy, the installed runtime or the launcher file cannot be used | one line in the hold log |
| 1 | wrong arguments, a wrong or missing home, a harness that is not on `PATH`, a missing required secret, a store that is forbidden, unsafe or changed during injection | standard error |

The injector's own failures keep their exit status. If `current` leads nowhere, the wrapper itself fails before the launcher runs: no hold is recorded, and the shell wrapper exits 126 or 127. An Antigravity worker also needs `callboard` on `PATH`, because its startup hook delivers the role while it joins. The hold log is `hold_log` in the file, by default `~/.local/state/slimemold/launch-holds.log`. A hold from before the launcher file is read, or caused by the file itself, is always recorded in the default place.

**Moving to it** from older wrappers goes one harness at a time: write the file, then replace that harness's wrapper. The other wrappers can stay as they are. For Antigravity, also register the startup hook that the file names in the home's `.gemini/config/hooks.json`, in a group whose name sorts after the Hooklinesinker group, and point `launcher_source` at the new wrapper. Once every harness is in the file, you can drop the wrappers: set `launcher_file` in the sync config, take `wrapper_dir` and `launcher_source` out of it, make sure that `bootstrap_python` is the Python of the Slime Mold installation, and run `slimemold sync`. Programs that only the wrapper folder held, such as `agy` or `tmux`, must then be on the `PATH` of whoever starts workers.

**Rolling back.** A build from before `slimemold launch` needs `wrapper_dir` and the `fleet-<harness>` wrappers, and refuses `program`. Before you roll back to one, restore the wrappers, `wrapper_dir` and `launcher_source`, take `program` out, and run `slimemold sync`, so that the launch entries call the wrappers again. To return to an older wrapper, put it back; the launcher file can stay. Before you roll Slime Mold back to a build without `slimemold.launch`, first restore the older wrappers, and for Antigravity also the older `launcher_source` and startup hook, then move `current`. With the new wrappers on such a build nothing starts. Keep a runtime on disk while a session started from it still runs.

[How the launcher works](launcher.md) covers the steps and the Python API for wrappers that need their own code.

## Fork a session

`slimemold fork start` starts a Claude Code, Codex or Pi session that was forked from another one, in a tmux pane of its own. You can then talk to a copy of a busy agent while the original keeps working. For a Claude Code, Codex or Pi agent of your sync config, [`slimemold attach NAME --fork`](#attaching-to-a-copy-of-an-agent) does the whole of it in one command. `fork start` takes on standard input the receipt that [Ringleader](https://github.com/nielsmadan/ringleader) prints for the fork, starts exactly that session and prints where it runs:

```sh
rl session fork-checkpoint ... > receipt.json
slimemold fork start --original alder --effort high < receipt.json
```

```json
{"version": 1, "status": "started", "operation_id": "0123…", "session_id": "5e0c…", "tmux_socket": "/private/tmp/tmux-501/default", "tmux_session": "alder-fork-1", "tmux_pane": "%7"}
```

`status` is `already_running` when the pane was there before. Attach with `tmux -S <tmux_socket> attach -t '=<tmux_session>'`, and end the fork as you end any Claude, Codex or Pi session.

**You need** [the launcher](#the-launcher) with its file and a `[claude]`, `[codex]` or `[pi]` table (matching the receipt's harness) whose `home` is the home the fork was written to, the harness CLI (`claude`, `codex` or `pi`), tmux 3.2 or newer (on your `PATH` or in a directory the launcher file names) with a running server, and a receipt with `version` 1 and `harness` `claude-code`, `codex` or `pi`. Slime Mold does not make the copy; Ringleader does.

| Option | Meaning |
| --- | --- |
| `--original NAME` | what the fork is told it is a copy of; the receipt does not say. [Usage reports](#daily-token-usage) credit the fork to this name, so give the agent's exact name |
| `--effort LEVEL` | effort level for the receipt's harness: `low`, `medium`, `high`, `xhigh` or `max` for Claude (`--effort`); `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max` or `ultra` for Codex (`model_reasoning_effort`; `persistent` is refused because it lets the fork work on by itself); `off`, `minimal`, `low`, `medium`, `high`, `xhigh` or `max` for Pi (`--thinking`). A level that does not fit the receipt's harness is refused with `invalid_request` and starts nothing. On Codex 0.179.0, `none` through `max` are sent verbatim in `reasoning.effort` even when the model's catalog does not list that level, while `ultra` shows `ultra` in the TUI and maps to a lower wire effort (`xhigh`, `max` or `medium` depending on the model). On Pi, if the model itself does not support the chosen level, Pi quietly clamps `--thinking` to a supported level (to `off` on non-reasoning models, or otherwise searching upward first and then downward, e.g. `xhigh`/`max` down to `high`) |
| `--notice-file FILE` | text to put before the notice; UTF-8, at most 256 KiB. The copied history does not hold the original's system prompt, so name its role file here if the fork should keep that role |
| `--socket PATH` | the tmux server to use, by default the one you call from |
| `--config FILE` | the launcher file, by default the one [`launcher_file`](#the-launcher) names, else `~/.config/slimemold/launcher.toml` |

**What the fork is told.** A notice at the end of its system prompt (`--append-system-prompt-file` for Claude, `-c developer_instructions=…` for Codex, `--append-system-prompt` for Pi), which takes precedence over the text before it, says that it is a fork and of whom, gives its own numbered name (`<original>-fork-<number>`) towards other agents, says that it must never join, answer or send as the original's handle, that the original goes on with its own work, and that decisions have to be written down where the original will find them. The notice is in every request, also after a compaction (and on Codex, also after `/new` and `/model` in the same process). The first message says the same briefly, including the fork's name, so the fork makes one request as soon as it starts. Claude Code and Pi also receive `--name <name>` so their own display title matches; Codex CLI has no title flag, so `slimemold sessions` and the picker show the fork's name instead. Numbers are tracked per agent in a monotonic counter under `fork-starts/counters.json` and are never reused after a fork ends (a damaged counter file is refused rather than silently reset).

**Its model** is the one in the receipt and no other:

- **Claude:** the start turns off the fallback models that Claude's settings can name, so an overloaded or unknown model shows its error in the pane where an ordinary session might switch to another one. The name is not checked beforehand. This was tested with Claude Code 2.1.355; another version could read the empty `--fallback-model` value that does it differently.
- **Codex:** the start runs a plain `codex resume` (no app-server, no `--remote`) with `--no-daemon`, `-C <cwd>`, `-m <model>`, `-c model_provider=<provider>`, `-c tui.resume_cwd="current"`, `-c check_for_update_on_startup=false` and `-c notice.hide_rate_limit_model_nudge=true`. The explicit `-m` and `model_provider` override `config.toml` defaults, profiles and the session's stored model. An unknown provider or a provider that disagrees with the session exits before sending a request and leaves the pane open; an unknown model warns and sends requests with that exact name instead of falling back, and HTTP 404/429/529 errors stay on that model. If the home's `models_cache.json` lists an upgrade target for the receipt's model, the start passes `-c notice.model_migrations={…}` so Codex does not pause on an upgrade prompt whose default choice switches models; when no cache entry exists or the file cannot be read, Codex starts without that override and asks visibly (choose **Use existing model** to stay on the receipt's model). Slime Mold does not grant folder trust or hide warnings: a folder without a trust decision makes Codex ask before sending any request, an explicitly `untrusted` folder stays untrusted and opens restricted, and a missing login shows the sign-in screen; in all three cases the pane stays open and counts as running so the person at the terminal can decide. Tested with Codex 0.179.0.
- **Pi:** the start passes `--provider` and `--model` separately (which keeps model IDs containing `/` or `:` intact, exits on an unknown provider, and stays on the requested model when credentials are missing instead of falling back to another provider) together with Slime Mold's Pi adapter, `--slimemold-exact-model`, and `--slimemold-fork-ready`. Because Pi's `--model` otherwise fuzzy-matches unknown IDs or strips `:<level>` suffixes and `<provider>/` prefixes and quietly runs another model, the adapter checks the resolved `(provider, id)` on the process's first `session_start` (whatever the reason, treating a missing model as a mismatch) and exits before the first request on any mismatch, leaving the pane open with the reason. `fork start` counts a Pi fork as running only once that check has passed and the process has stayed for three seconds, so a slow extension load followed by a mismatch is still refused with `start_failed` and keeps the pane open. Tested with Pi 1.11.0 (including verifying that the notice still reaches the provider on turns after `/compact` in the same running Pi).

**Its environment** comes from the tmux server, not from the caller: only the variables the launcher passes on, those under `pass` in its file, and, without an `[injector]` table, the named secrets. So without an injector the secrets must be in the environment the tmux server was started with. `PATH` is the server's too, with the launcher file's directories around it. No `SLIMEMOLD_*`, `BELLHOP_*` or `CALLBOARD_*` variable gets in from the caller or the tmux server; one that your launcher file or its injector sets does. The fork has no agent name, no launch ID (`SLIMEMOLD_LAUNCH_*`) and no worker join hints (`SLIMEMOLD_SPORE_*`, `SLIMEMOLD_CODEX_SPORE_STARTUP`). For Codex, `codex` runs directly without `codex_host` (so there is no `slimemold.exit` tool) and `CODEX_HOME` is checked against `[codex].home`. For Pi, Slime Mold's Pi extension is still loaded as in every other Pi start, and `PI_CODING_AGENT_DIR` is checked against `[pi].home`. A startup hook of yours still runs and may give the fork a handle.

**Running it again** with the same receipt (also when Ringleader reports `already_created`) finds the running pane and starts nothing, whatever the other options say (as long as `--effort` fits the harness). A closed fork cannot be reopened: make a new one. Claude and Pi do not store the fork notice in the session file, so `claude --resume <session_id>` or `PI_CODING_AGENT_DIR=<home> pi --session <native_path>` typed by hand opens the conversation without the notice and without the model safeguards. Codex keeps the first launch's `developer_instructions` until the next compaction, so `CODEX_HOME=<home> codex resume <session_id>` typed by hand without `developer_instructions` loses the notice at the next compaction and runs without the model and startup safeguards.

A refusal is `{"version": 1, "status": "refused", "error": {"code", "message"}}` and quotes nothing from the session:

| Code | Exit | Meaning |
| --- | --- | --- |
| `invalid_request` | 2 | an option is wrong, `--effort` does not fit the receipt's harness, or no tmux server was named; a missing or unknown option gives a usage message instead |
| `invalid_receipt` | 1 | the receipt is incomplete, of another version or harness, or its paths do not exist or belong together |
| `paused` | 75 | the clock is [paused](#service-pause), and no fork starts while it is |
| `start_unavailable` | 69 | the clock policy or the installed runtime cannot be used |
| `launcher_unusable` | 1 | the launcher file, the `[claude]`/`[codex]`/`[pi]` table or home, `claude`/`codex`/`pi`, or a secret is missing or wrong |
| `tmux_unavailable` | 1 | no tmux server answers at that socket, or `tmux` was not found |
| `state_unusable` | 1 | the record of the start cannot be kept |
| `busy` | 1 | another fork is being started |
| `start_failed` | 1 | the fork ended before Claude, Codex or Pi had run for three seconds; its pane stays open and shows why |
| `fork_gone` | 1 | the fork was started before, and its pane has ended or never opened |
| `receipt_changed` | 1 | the operation or the session was started with another receipt |
| `other_server` | 1 | the fork was started on another tmux server, or that server has ended |
| `unsure` | 1 | the fork was started, but its pane cannot be confirmed; look for it before you make another |

After the first eight nothing was started, and you can use the receipt again. After the others you cannot start it again. The record of each start is in `~/.local/state/slimemold/clock/fork-starts/` of the account, whatever `XDG_STATE_HOME` or `HOME` says in the calling shell. Keep it: without it, a second call would start a second session on the same conversation. Fork and side-session records keep their `schema_version` 1 format, and `counters.json` in `fork-starts/` and `side-sessions/` is ignored by older builds, so rolling back to an older Slime Mold still returns to running forks and side sessions opened by this build (only new forks opened on an older build ignore `counters.json` and use the old naming until upgraded again).

## Scheduler

To publish the schedule, add `schedule_file = "jobs.schedule"` to the **top level** of the sync config and run `slimemold sync`. This replaces the generated file, including removing rows for retired agents. It doesn't start a clock or a session. Leave `schedule_file` unset to keep scheduling out of sync.

```sh
slimemold tick                     # preview: no writes or service calls
slimemold tick --help
```

By default an interactive tick reads `schedule_file` from the same config as sync. Select a config with `--config FILE` **or** a standalone schedule with `--schedule FILE`, not both. For isolated tests set `--state-dir DIR` as well, to separate the lock and records. An explicit `--apply` dispatches work. Run it against the intended Bellhop/Callboard instance: when using the sync config, apply rejects a mismatched `$XDG_CONFIG_HOME/bellhop/config.toml`.

Schedule files accept blank lines, full-line `#` comments, and one JSON object per job line (at most one job of each action per agent). Sync marks its file with a comment header; the format is not strict JSON Lines. For example, `{"agent":"example","action":"launch","cron":"10 9 * * 1-5"}`. Actions are `launch` (skip while already running) and `restart`; a `restart` row can also carry `"only_idle": true`. No prompt files or shell commands are evaluated. The five numeric cron fields support wildcards, lists, ranges, and steps on wildcards/ranges. Sunday is 0. Day of month and day of week are ORed when neither starts with a wildcard. Bad rows are reported without suppressing valid jobs; a missing or unreadable schedule fails the tick.

Setting `restart_only_idle = true` in an agent manifest (requires `restart`) adds `"only_idle": true` to its `restart` row. Right before sending the save-and-exit notice, the clock checks the session's state and whether an attached terminal client had input within the last 60 minutes (matching clients on the agent's pane or session, linked and grouped sessions included), with one of three outcomes:

- **Idle and terminal not in use:** the clock restarts the agent as usual. An attached terminal whose last client input is more than 60 minutes old does not hold the restart. Once the notice is stored, everything proceeds as for an ordinary restart, recovery included, even if the agent starts working on it.
- **Not running:** nothing is started on that tick or on any later tick of the same slot window. An earlier restart whose notice was already sent still gets its replacement.
- **Busy, waiting for an answer, terminal in use, or state unknown or unreadable:** the clock leaves the session alone and checks again on each later tick of the same slot window. If the window closes without an idle look, it gives up for that night and tries again the next night.

When such a restart is not carried out, the clock writes one final `slot` event for that agent and night with `status: "skipped"` and the `reason` (visible in `slimemold log --json` with `outcome: "skipped"` and `outcome_class: "skipped"`). The intermediate checks during the slot window do not fill the log or count as errors, and a skipped night is not a missed restart in `slimemold health`. `slimemold tick` without `--apply` previews the slot without calling services and states the `only_idle` rule in `reason`. State for deferred and skipped slots is kept under `skipped/` in the clock state directory (pruned after 24 hours; older builds ignore it, and an unwritable record never stops a restart or fails a tick). An older build refuses `restart_only_idle` in `agent.toml` and refuses a schedule row carrying `only_idle`: remove `restart_only_idle` from definitions and regenerate the schedule with `slimemold sync` before rolling back.

Setting `wake = "09:10"` in an agent manifest adds one `launch` row a day at that local time: an agent that is not running is started once, and one the clock finds running is left alone and sent nothing. As with every scheduled launch, there is one narrow exception: if something else starts the same agent in the moment between the clock's last look and its launch request, Bellhop hands the clock's one-line start prompt to that fresh session as an ordinary message; it assigns no task. It is for an agent that runs only while it has work, so that work it has noted for itself is picked up again. `wake_days = ["wed", "sat"]` limits that row to those local weekdays, out of `sun`, `mon`, `tue`, `wed`, `thu`, `fri` and `sat`; it needs `wake`. `wake` and `keepalive` cannot be combined, since each agent has at most one `launch` job. A build without `wake_days` refuses that key, and a build older than `wake` refuses both: remove what the target build refuses and regenerate the schedule before switching builds. Without `wake_days` the wake is daily.

Setting `keepalive = true` in an agent manifest adds a `launch` row at minutes 0 and 30 of each local hour. A live session is left running. When the same agent has a daily restart, the restart takes precedence throughout its slot window, regardless of row order. An issued restart keeps priority during recovery. After recovery, the clock can launch a missing agent again once the previous session’s teardown is confirmed. A later restart slot of an agent that is not running waits in the same way while an earlier restart of it is unfinished: it is reported as `deferred` with the reason `previous restart teardown not confirmed`, and launches if the earlier session is confirmed gone, or its pending record is pruned, while the slot's window is still open; after that the next slot or keepalive launches the agent. A restart whose exit notice to a running session is on record is not held: its replacement is launched as before. If an unfinished Codex restart has no recorded process generation, keepalive defers while that pending record remains. The same holds for an agent now on Codex when the clock has no note of which harness the old session ran on. The clock normally prunes the record after 24 hours. A duplicate action makes all jobs for that agent invalid. Changing the action of a slot with an existing pending record reports a schedule error for that slot. To downgrade to a build that supports one job per agent, remove the keepalive setting and regenerate the schedule before switching builds.

Every five-minute tick looks at **local target minutes from −5 to +5 inclusive**, so a job can start early. It handles the first unfired minute per job per tick; a never-started slot is not replayed outside that window. An already-issued restart can finish for another 30 minutes: recovery only reconciles the recorded session and never sends a new exit request after the cutoff. The slot key contains the agent and local date/minute, so the repeated autumn hour doesn't repeat a completed slot. State defaults to `$XDG_STATE_HOME/slimemold/clock` (or `~/.local/state/slimemold/clock`). Each apply tick prunes slot files older than 24 hours, reporting individual cleanup failures without skipping healthy jobs. Slot events carry a machine-readable `status`, with a separate `session_id` or `reason`; fatal tick errors are JSON on stderr. Every clock and nudge event, on either stream, carries `at`: the UTC Unix second at which it was written, not the slot's scheduled minute. An advisory file lock holds the tick PID; a dead holder releases it automatically. An applying tick takes the lock under a 30-minute self-deadline. An overlapping tick reports a busy or overdue lock rather than killing a PID from a file.

For a running agent, the clock records the old session ID **before** asking it to save and exit. It stores a no-ping Callboard DM, then rings only that session ID with a keyed, non-waking Bellhop pointer. The ring is sent with urgency `now`, so it also reaches a session in the middle of a turn: the notice is valid only until the slot window closes, and it asks a busy session to finish what it is doing first. The steward checks the pending record in its configured state directory, saves `memory.md` and `state/current.md`, and exits when safe. The clock sends due notices before waiting, polling one shared session inventory with backoff and a 270-second deadline per notified session. A session whose teardown is not confirmed by that deadline is logged as `awaiting_exit`, which is not an error: a later tick starts its replacement once it has gone, up to 30 minutes after the slot window closes. `awaiting_exit` means only that the notice DM was stored and teardown is unconfirmed. It does not mean the Bellhop ring was delivered, so it does not clear an earlier delivery error for the same slot. A scheduled restart never kills a steward. A partial inventory is not proof of exit. For a live Codex restart the pending record also captures the old server, terminal and pane process IDs and the tmux target. Even if Bellhop already shows a fresh binding, the clock checks that those old processes and the old pane are gone before completing the slot. Uncertain inventory defers the restart. A DM or acknowledgment is not proof of exit.

**When the agent's harness has changed** since its session started, the restart works like any other. The harness the old session runs on decides how its exit is confirmed: for Codex its old processes and pane must be gone as well. The definition decides what starts next. When the clock records a restart it notes the old session's harness in `old-harness/` in its state directory, one file per slot, removed with the pending record. An older build ignores that directory. Without the note, for a restart recorded by an older build, an agent now on Codex can wait where the clock cannot tell that its old session ran on another harness.

While it works on a restart the clock also writes `phase` events, each with the slot's key, so the time a restart took can be read from the log or the run history:

| `phase` | Written when | Carries |
|---|---|---|
| `notice-stored` | The save-and-exit notice was stored on Callboard | `message`, the Callboard message ID |
| `ring-accepted`, `ring-failed` | Bellhop accepted the request to ring the old session, or reported that this ring failed. A request whose outcome is unknown has neither row | `message`, and `attempt`, the notice attempt |
| `old-gone` | The clock had the full proof it needs before a replacement may count: the old session absent from a complete inventory and, for Codex, its old processes gone. Written whether the clock then starts the replacement or finds one already running | |
| `launch-requested` | The clock asked Bellhop to start a session, for a restart's replacement or for a `launch` job | `cause`, the launch cause given to Bellhop |

The replacement being confirmed is the slot's `fired` event. Each row is the time the clock observed something, not the time it happened: an accepted ring is not a delivered one, and `old-gone` is when the clock first had that proof, in the same tick or a later one, which says nothing about how long before that the session exited. A phase that was never observed has no row; `awaiting_exit` does not stand in for one. `old-gone` is written at most once per slot per tick; a slot recovered over several ticks can show it more than once, and the earliest is the first confirmation.

Phase rows are held in memory, each with the time it was observed, and written together once the tick has finished dispatching, just before its closing event. Writing them therefore never delays or blocks a notice, a wait or a launch, and they follow the slot events in the log: order them by `at`, not by position. If they cannot be written, the restart goes on and the tick's closing event counts them in `unwritten_phases`. A later overlapping tick reconciles the journal with Bellhop; only a fresh, reachable binding earns a fired marker. Don't delete pending records to retry an ambiguous start.

Interactive restarts use the caller's joined Callboard identity as resolved from the process tree, not inherited session-ID overrides. Agents must be joined on Callboard under their configured names. No tokens or SSH agent are passed by the clock.

Service ticks (`--as-clock`) require a root-owned `/etc/slimemold/clock.toml` holding `clock_recipients = ["example"]`, a `pause_marker` path, or both. Its directory and file must not be writable by group or others. The [recipient list](#the-recipient-list) can narrow the administrator’s list but cannot expand it; without one, the installed `recipients.toml` [decides alone](#the-recipient-list). A list that is there but empty or malformed is refused, and so is an empty file. Preview checks recipients locally. Service mode uses the account's default config and state locations, ignores caller XDG overrides and refuses `--config`, `--schedule` and `--state-dir`. This constrains this CLI, not other same-user Callboard clients. Notices use the provisioned, route-less `slimemold-clock` participant and refer to a validated slot relative to the steward's own configured state directory.

Install and activate the clock LaunchAgent separately from `sync`. Slime Mold ships a built-in multi-lane clock supervisor (`slimemold clock`) and plist generator (`slimemold clock plist`), documented in full in [the clock service guide](clock-service.md) and [the example clock-service config](clock-service.example.toml):

- **What it runs:** four independent lanes from `/etc/slimemold/clock-service.toml` (or `--config` interactively) — `tick`+`nudge`, `poll` (waiting boundedly on `tick` so neither blocks the other), `resources sample` (`Nice 5` + throttled disk I/O), and always-on `waiting serve` — plus an optional daily `models` lane and optional `[[timed_jobs]]`, with narrow per-job `[injector]` secret isolation via `clock_exec` and rotating 1 MiB × 3 logs.
- **Discovery:** Slime Mold checks `~/Library/LaunchAgents` and `/Library/LaunchAgents` for a single plist whose label ends in `.slimemold-clock` or `.slimemold-tick` (such as `org.example.slimemold-clock` or `org.example.slimemold-tick`). Both supervised (`slimemold clock run`) plists and legacy (`slimemold-clock` wrapper) plists are supported; finding more than one matching plist fails `selfcheck`, `cycle`, and `health` rather than guessing, and `clock plist --out` refuses to write a second matching plist into a scanned `LaunchAgents` directory.
- **Trust:** in `--as-clock` mode, `clock-service.toml`, the plist, and every parent directory must be protected from writes by the service account and owned by root or the protected installation owner. Executables in `[injector].command` and secret-bearing job `argv` are not refused if writable by the service account (it can invoke the injector itself), but `slimemold clock plist` warns on stderr for each writable path or parent directory.
- **Install & switch over:** write `/etc/slimemold/clock-service.toml` (listing replaced agents under `replaces = [...]`), prepare the replacement plist outside `LaunchAgents` with `slimemold clock plist --label <label> --home <service-home> --out <path>` and check who can write the injector and each program that gets keys, unload any legacy `.slimemold-tick`, `resources`, or `waiting serve` LaunchAgents **first** (`launchctl bootout`) before moving/linking the new plist into place, and bootstrap it (`launchctl bootstrap`). Valid, trusted runtime edits to `clock-service.toml` are picked up automatically; changes to `log_dir`, `drain_limit_secs`, or `session_type` still require regenerating and reloading the plist.
- **Inspect:** run `slimemold clock status --json`, `slimemold health --json`, `slimemold selfcheck --json`, or `launchctl print gui/$(id -u)/<label>`, and check `tick.log`, `resources.log`, `waiting.log`, `models.log`, and `supervisor.log` under `log_dir`.
- **Upgrades & stop:** replacing the `slimemold` binary, making a valid runtime edit to `clock-service.toml`, or running `launchctl bootout` (`SIGTERM`) stops `waiting` immediately, starts nothing new (including no `nudge` after a finishing `tick`), lets every currently running timed step finish within its own timeout under `drain_limit_secs` (`ExitTimeOut = drain_limit_secs + 30`), leaves detached Bellhop/tmux agent sessions untouched, and exits `0` so launchd starts the new build or config.
- **Roll back:** `launchctl bootout` the supervised plist and restore the legacy `.slimemold-tick` (and any legacy `resources`/`waiting serve`) plists **before** switching `current` back to an older build, then `launchctl bootstrap` the legacy plists. `launcher.toml`, `config.toml`, `/etc/slimemold/clock.toml`, `history.sqlite3`, and scheduler journals are unchanged; older builds ignore `clock-service.toml`, `clock-supervisor.json`, and `clock-supervisor.lock`.

If you write a LaunchAgent plist by hand (or use the legacy `slimemold-clock` wrapper), set `ProcessType` to `Interactive` (`slimemold clock plist` sets this automatically):

```xml
<key>ProcessType</key><string>Interactive</string>
```

Without the key, launchd limits the CPU and disk use of the clock and of every command it runs. On a busy machine, a task list command that is quick in a terminal can then exceed its 5-second limit, so the poll cannot read that list. Run history may show `list timeout`.

## Service pause

The clock reads `pause_marker` only from the administrator's clock policy. Without the key there is no pause switch. If configured, the path must be absolute. A marker of any type, including a dangling symlink, holds service `tick` and `nudge`. So does a directory the shared user can change or whose safety cannot be established. A held invocation reports `status: "paused"` and why, then exits 0 without dispatching, sending a nudge or advancing its rotation. The event's `decision` is `paused` for a confirmed marker or `unavailable` when it could not be checked. An unavailable directory needs repair; resuming does not fix it. The check is at command entry; it does not stop work already admitted or running. Interactive tick and nudge remain available.

One thing the service tick still does under a confirmed pause is a shutdown the marker asks for: see [a shutdown on request](#a-shutdown-on-request).

`slimemold policy start-check --json` is a read-only check for the fleet launcher. It prints one object with integer `schema_version: 1`, a `decision` and a string `reason`. Continue only on exit 0 with `allowed`; exit 75 with `paused` is a hold. Any other reply, timeout, or exit/decision mismatch is unavailable and also holds the start. In particular, exit 69 with `unavailable` means the policy or marker location could not be verified. The check uses the installed policy with no caller override.

Before enabling the switch, confirm the upgrade and rollback order with the administrator. The recipient-only policy works with the previous clock reader; a policy with `pause_marker` does not. Before adding the key, verify the deployed checker, both guards, and a compatible rollback target. The protected marker directory must already exist and be readable by the shared user. Clear a pause with the command that set it: the watchdog's authorized [resume operation](../watchdog/README.md#kill-switch) or [`slimemold-fleet start`](../watchdog/README.md#stop-and-start-the-fleet). Check the launcher and Callboard logs for holds and retry only the intended wakes; resuming does not replay them.

## When a provider runs out

While a provider's allowance is used up, its agents can run on the other providers. For that,
`strengths.toml` in `agents_dir` says which models are about equally strong, one row for each strength:

```toml
[light]
openai = { harness = "codex", model = "mini-example", effort = "low" }
anthropic = { harness = "claude", model = "haiku-example", effort = "medium" }

[strong]
openai = { harness = "codex", model = "gpt-example", effort = "high" }
anthropic = { harness = "claude", model = "opus-example", effort = "high" }
```

Every row has to name the same providers, and `sync` refuses the table otherwise. The provider follows
from the harness: `anthropic` for `claude`, `openai` for `codex`, `google` for `antigravity`, and for
`pi` the part of the model's name before the first `/`. The names of the rows are yours, and their order
means nothing.

An agent belongs to the row that has the `model` of its definition on the agent's own provider, whichever
harness either of them uses: `openai/gpt-example` on Pi is the same model as `gpt-example` on Codex. The
effort counts only if several rows have that model. `strength = "strong"` in an `agent.toml` names the
row instead. **An agent that fits no row waits when its provider is out,** and every `sync` names such
agents, not only the first. Without the file, all agents of the provider wait.

**Where an agent runs** follows from the table, its [nightly place](#moving-agents-at-night) if it
has one, and which providers are out.

- An agent starts on its nightly place if it has one. Otherwise it starts on the engine of its definition.
- When that provider is out, it runs on the engine its row has for one of the providers that are left.
  The agents displaced by the outage are shared evenly, in each row and in all, give or take one.
- If no provider of the table is left, it waits.

Whenever a provider goes out or comes back, the shares are made even again, and agents keep their place
as far as the shares allow. With three providers of which two are out, everybody runs on the third. When
one of the two returns, it gets back the agents that had their place there and half of those displaced by
the other. With the same providers out, a new agent goes where fewest of its row are.

```console
$ slimemold provider out openai --until "2027-01-28 10:20"        # preview: what would happen
$ slimemold provider out openai --until "2027-01-28 10:20" --yes  # do it
$ slimemold provider back openai --yes                            # end it early
$ slimemold provider status
```

**`provider out --yes`** records the outage and renders every agent's entry for it. `--until` is local
time and has to lie ahead. Then, a few at a time as [`restart --all`](#restarting-an-agent-now) does:

- A session that runs on a provider that is out is asked to save and exit, and its agent is started
  again in its new place. Every other agent whose place changed changes when it starts next.
- A session that still runs after 270 seconds is left alone, and its line names the command that
  would end it; [`--force`](#ending-sessions-that-do-not-answer) ends it. If it exits within the next half hour, the clock starts the agent in its new place.
- **A running session of an agent that has to wait is left alone.** It can use what is left of the
  allowance until its turn ends. Once that session has ended, the agent cannot start until its
  provider is back. `restart` leaves it alone too; only a shutdown of the fleet asks it to exit.
- The session that gave the command, and an agent that is not on the
  [recipient list](#the-recipient-list), is named and not asked. It changes when it starts next.

Claude Code, Codex and Antigravity each run on one provider, so the harness says which provider a session
runs on, whatever its agent's place is by now. Pi serves several. For it, `provider-out.engines.json`,
beside the sync config, keeps since when the Bellhop entry of each agent has named which provider, and
the start of the session says which one it was launched on. If that is not certain, the session is named
with the command that restarts it, and not asked, unless every provider that could be meant is open. That
holds for a session from before this record, so for each Pi session from the first `slimemold sync` of a
build that writes it until its next start, and for one launched within ten seconds after a change. If you
switch the model inside a running Pi session or change its entry by hand, the record does not see it, and
the session may be asked although it runs on another provider; that costs one restart.

The command settles whom to ask when it begins, and looks again when an agent's turn comes. If the time
of the provider is over by then, or another session of the agent has come up on an open provider, nobody is
asked. An agent that was just starting on a provider that is out is named too; run the command again for
it.

An agent that waited for another provider whose time is over by now is started as with `back`. Both
commands also start an agent that is down because an earlier run, or a `restart`, was interrupted after
its session had exited, whichever provider it is on.

If a moved agent does not come back, the groups after it are left alone, since its new place may not
work at all.

A group with a session that does not answer takes about five minutes, so an agent should run the
command in the background, as a job of its own session. It must not detach it, as with `nohup … &` from a
shell that then ends: the command could no longer tell whose session gave it, and would ask that one to
exit too.

**`provider back --yes`** renders the entries for the provider again and starts the agents that waited
for it and do not run. An agent on another provider goes on working and changes when it starts next,
unless its session is still on a provider that is out: then it is asked as above.
One that could not be started is kept on record, shown by `status`, and tried again when you repeat
the command.

#### Ending sessions that do not answer

`provider out --yes` and `provider back --yes` end no session themselves unless `--force` is given. A
session whose allowance is used up may no longer be able to act on the request to exit. With `--force`,
one that was asked in this run and still runs after 270 seconds is ended by closing its tmux pane, and its
agent is started again in its place. **That cannot be undone, and work the session has not saved is
lost.** The rules, the record and the alert are those of [`restart --force`](#restarting-an-agent-now): the
session must have had its notice for at least 60 seconds, and its pane is checked again right before.
A session whose notice was never found in its transcript is left alone, and its line names the command
that ends it anyway. Right before, the command also looks again whether the agent still has a provider
that is open, and leaves its session alone if not, since the agent could not be started again. A preview
with `--force` names the sessions that could be ended.

`--force` ends only a Claude Code, Codex or Antigravity session, since each of these runs on one provider,
and only one that the command found when it began and that was asked to exit. A session that came up since
may be asked, but is never ended. A Pi session can change its provider while it runs, so it is asked and
named, but never ended. A session that an interrupted restart has asked before gets no second message, and
is ended under the same rules. Right before each end the command looks whether the provider is still out,
and ends nobody once its time is over. `--force` also leaves alone an agent that has to wait, the session
that gave the command, and an agent that is not on the recipient list. The return at the given time never
ends a session.

To spare the session that gave the command, `--force` has to know it, and is refused if it finds none.
That is so in your own shell, and also when an agent has detached the command or runs it in a new tmux
window. `--no-session` goes on without: **then nobody is spared, not even the session that calls.** Use it
only from a shell that no agent works in.

#### Repeating, refusals and output

Both can be repeated at any time. That finishes an interrupted run and asks nobody twice; `out` with
another `--until` changes the time. While starts are [paused](#service-pause), the entries are rendered
and nobody is asked or started. Both refuse when a definition, a prompt or the sync config has changed
since the last `slimemold sync`, so that they never put a change into effect that nobody has looked at:
run `sync` first. They use the clock's own sync config.

They ask no terminal of their caller, so that an agent can run them for you. `slimemold log` shows a
`provider-request` event with the account, the programs the command was started through and, where
Bellhop knows it, the agent, and as `ending` whether `--force` was given, followed by the events of a
restart. Exit status is 0 when everything is
done, 3 when an agent has not moved or started yet, 2 for a refusal and 1 for an error.

`provider status` names the providers that are out, until when and since when, who recorded it, what
each affected agent starts on next and whether it has a session now, and the worker profiles that
are left.

All take `--json`; with `--yes`, progress then goes to stderr. Times (`until`, `since`) are Unix seconds.
An agent's `session` is `null`, or its harness and whether its process was `verified`. What an agent
starts on has a `state`: `own` and `moved` come with `provider`, `harness`, `model` and `effort`,
and `waiting` with the `providers` it waits for. A provider whose time is over is `passed` until a sync
has put its agents back, and `not_started_yet` lists agents that are back and could not be started. A
preview gives `before` and `after` for each agent that would change, `starts` for those that would be
restarted or started now, `could_end` for the sessions `--force` could end, `left_alone` with the reasons, `refused` when `--yes` would be refused, and
`already_out_until`, the time on record when the provider is out already. With `--yes` the document has
the `moved` and `waiting` agents, one result per agent as in `restart --json`, and `finished`.

What is out stands in `provider-out.json` beside the sync config, private to your account, with the
two times and who recorded it, and which agents moved where, wait, or are still to be started. The file
never holds a model: an agent only ever runs on what its reviewed definition or the reviewed table
names. While a provider
is out:

- `slimemold sync` renders each of its agents in its place and touches no session.
- An agent that fits no row, or for which no provider is left, waits for its provider. `sync`
  renders its entry without a command, so that Bellhop cannot start it either; Bellhop keeps the
  messages to it. The clock defers its slots with the reason, and asks no such agent to exit for a
  restart; [`slimemold restart`](#restarting-an-agent-now) leaves it alone too, also with `--force`. A [shutdown](#bringing-the-fleet-down) of the whole fleet still asks it. The nudge, the poll's messages, the resource findings and the recovery of unreached
  messages hold what is meant for it. `attach` does not start it, but still opens a session of it
  that is running.
- A new [dispatch by level](#spore-task-requests) skips that provider. If it goes out after
  dispatch, `slimemold spore start` refuses the saved profile and tells the lead to dispatch
  again under a new task key. With direct profile selection, `dispatch` and `spore start` name
  the profiles that can be used. A worker that is already running goes on.

**When the time is over,** everybody goes back without a command. Profiles can be used again at once, and
the clock's next `tick --apply` puts the entries of the agents back. It interrupts nobody:

- An agent on another provider changes when it starts next, such as at its daily restart.
- An agent that waited is started right away if messages wait for it in Bellhop. Otherwise it starts at
  its next time in the schedule. If Bellhop does not say how many messages wait, an agent without a
  time in the schedule is started right away too.
- A start that Bellhop refuses is tried again at each run. One that was accepted and then failed is
  tried again within half an hour: until then Bellhop answers the repeated request with the first one.
- If another provider is still out, its agents are shared out again, as after `provider back`.

The clock reads no definitions for this. It uses `provider-out.sides.json`, beside the record, in which
each `sync`, `out` and `back` keeps the row of every agent and its entry for each provider. So a
definition or a table that has changed since then, or is broken, keeps nobody on the wrong provider and
is not put into effect unseen. The agent goes back to its nightly place or the definition of the last
sync. If that file is missing or damaged, the agents stay where they are and the run fails with what
helps, `slimemold sync`.
A failure that lasts is recorded at every run, but fails only one run in half an hour, so that it does
not send an [alert](#alerts) every minute.

The clock also finishes a `sync`, `out` or `back` that was cut short before it had written the entries,
from the same file, so with the definitions of the last `sync` that was completed. It asks no session to
exit: run `out` again for that.

While the clock is [paused](#service-pause), the return waits too. `slimemold log` shows it as
`provider-return` events. A `sync` or `provider back` run after the time does the same for the entries.

While a provider is out, the daily digest has a line with its name, the time and the agents that moved
or wait, and [`slimemold work --json`](#open-work) has them under `providers`.

While `provider-out.json` is unreadable, `sync` changes nothing and no agent or worker is started. The
clock reports the error wherever it would have started or messaged one. Correct the file, or remove it
and run `slimemold sync` right away to restore the nightly places and the agents' own engines.

The entry of an agent that waits also gets `unavailable`, the reason with the provider and the time, which
Bellhop tells whoever tries to start or wake it. It goes when the command comes back. Bellhop knows this
key from 0.6.0 on, and an older one refuses its whole config because of it. So before each render with a
waiting agent, the installed Bellhop is asked with a small config of its own in a temporary directory, and
the key is left out unless Bellhop answers with its text. **If you go back to an older Bellhop** while
an agent waits, run `slimemold sync` right after installing it, which takes the key out. Until then
Bellhop delivers to nobody; to avoid even that, delete the `unavailable` lines by hand before.

An agent with a row gets the homes of all its harnesses in its Bellhop entry, so that Bellhop can still
reach a session started on another provider. Each needs a `[homes]` entry.

This protects nobody against an agent that wants to cheat. Every agent runs under your account and
can write the file or run a harness itself.

An older build ignores `strengths.toml`, so every agent of a provider that is out waits there, and it
refuses a definition that has `strength`. Before you roll back past this build, run
`slimemold provider back` for every provider that is out, take `strength` out of the definitions, run
`slimemold sync`, and remove `provider-out.json` if it is still there. Remove
`provider-out.engines.json` before you roll back past a build that writes it, because an older one does
not keep it up to date. A build that knows
`strengths.toml` but not `provider-out.sides.json` needs none of this, but returns nobody by itself:
run `slimemold sync` there after the time. If the clock's
state directory holds a `cycle.waiting.json`, run `slimemold cycle start` as well, because an older
build does not read it.

## Run history

Every applied `tick` and `nudge` also appends what it did to `history.sqlite3` in the clock's state directory, `cycle shutdown` appends one event for each [forced end](#with---force), and `attach` appends `attach-start` events when it [starts an agent](#starting-an-agent-to-attach-to-it). It is a record of what was observed, kept beside the scheduler's journal and lock, which still decide what runs. Previews write nothing.

One table, `events`, holds the rows. A command only appends to it; old runs are removed by pruning, described below:

| Column | Meaning |
|---|---|
| `seq` | Insertion order |
| `at` | UTC Unix second the row was observed |
| `run_id` | One ID per command invocation, `run_` and 16 hex digits |
| `trigger_id` | What caused the event, when it has a cause. A scheduled slot is `slot:` and the slot key, the same on every tick that works on that slot. A nudge that was sent is `nudge:`, the nudged agent, the Unix second it was sent and eight random hex digits, as in `nudge:sample__1800000000-1a2b3c4d`, so no two sends share one |
| `kind` | `run-start`, `event` or `run-finish` |
| `body` | A JSON object: for `event`, exactly the line the command printed, or for a `cycle-forced` or `attach-start` event what it recorded without printing |

`run-start` (job name, version, process ID, and `service`: whether it ran as the clock service or was started by hand) is written after the pause check and before loading the sync config or schedule. An unreadable policy is still recorded as a failed applied invocation. A held service apply writes a standalone `event` with its observation time, but no start or finish; a preview writes nothing. If the pause observation cannot be saved, it is still printed and the store error is reported separately, without changing the held command's exit status. History never holds up the schedule: when another process has the store locked, rows wait in memory and are written, in order, as soon as the store is free or when the command ends, where each write waits up to five seconds for the store before a store error is reported. The five seconds are a limit on each wait for the store, not on everything still to be written: several contended writes can take longer in total, and a write that still fails ends the attempt with the rows before it kept. The cost is a window: a process that dies while its start row is still waiting in memory leaves no row at all. So a gap in the history means only that no run was observed, and anything that classifies gaps must treat one as unknown, not as proof that nothing ran. An error the command reports on stderr is stored as the same event, and `run-finish` carries the exit status (with the error text only for a failure the command did not report as an event) and, in rows written since the field was added, `duration_ms`: how long the run took in whole milliseconds, on the monotonic clock. The event of a nudge that was sent also carries `message`, the Callboard ID of the message it sent, or `null` when Callboard's reply named none. It is stored before the nudge's own state is saved, so a send is on record even when that save fails. An applied `nudge` is a run even when no `[nudge]` table is configured. A run with a start and no finish was interrupted: no finish was observed, and nothing more is known about it.

History is kept for 30 days. After each `nudge` the clock service runs, it deletes up to 200 runs whose every row is older than that, whole runs only. The latest start, the latest success and the latest failure of each service job are kept however old they are, because health reads them. If a row of one of those kept runs cannot be read, nothing is deleted at all and the prune is reported as failed, since the readable run it would have fallen back on may be among the old ones. A `seq` is never used again, so an event ID from before a prune never names a different row. A store that is busy at that moment is left for the next run, and a prune that fails is reported as a `prune-history` error event on stderr without changing the command's exit status.

After pruning history, an applied service `nudge` also removes up to 200 launches whose records all have an `ended_at` older than 30 days and whose recorded PID/start pairs are all gone. A Codex launch needs both records to qualify; an ambiguous, unreadable, changed or still-live launch is left alone. This cleanup only removes record files. Health and previews stay read-only. A cleanup error is reported as `prune-launches` without changing the nudge's exit status.

Cleanup skips the entire directory if it has more than 8,192 entries, including non-record files. The error names the directory and limit. More nudges cannot clear an inventory that stays above this ceiling. Ask the operator to review the backlog and plan recovery that preserves live and uncertain evidence.

The same `nudge` then removes up to 200 files from `child-runs/` that were last written more than 30 days ago, unless a process of their launch is still running or its launch record cannot be read. A launch without a launch record (OpenCode, and Antigravity workers) goes by age alone. Links and other files are left alone. An error is reported as `prune-child-runs`. Records of [cleanup](#cleanup) runs older than 90 days go the same way, up to 200 at a time, with errors reported as `prune-cleanup-runs`. `usage refresh` ignores the whole folder while it holds more than 8,192 entries; later nudges clear such a backlog as the logs age.

`PRAGMA user_version` holds the schema version, 1. A store with a version this build does not know, or one that cannot be opened or written, is left untouched: the command still does its work, then reports a `store` error event on stderr and exits 1. Rows are checked when read, bodies included, and a row that does not hold the shape above is reported with its `seq` rather than skipped or passed on. A page of rows says how far it read, so a reader continues past a page that held only bad rows. A reader refuses a store whose schema version it does not know.

### Querying the log

`slimemold log --json` returns the 50 newest observations. Each entry has an event ID, observation time in Unix seconds, run ID, optional trigger and target, action, raw outcome, outcome class and optional detail. An entry from the GitHub poll, in the log and in a trace, also carries `repo`, the pull request `number` and the `finding`, each only where the recorded event has it: a poll that is switched off names no repository, and a message that could not be delivered names only its recipient. A start records only that the run began. A finish carries its recorded exit code and, when available, its duration in milliseconds. A paused event carries the original decision. Classes are `ok`, `pending`, `error` and `skipped`. Unrecognized outcomes keep their spelling and default to `pending`.

Use `--since <unix-second>` for an inclusive lower bound and `--limit 1..200` for the page size. Pass the returned `next_before` ID to `--before` with the same lower bound to continue. Records are ordered by observation time, then insertion sequence, both descending. The last page returns a null cursor. Malformed rows produce warnings while paging continues. The command opens history read-only, supports `--state-dir`, and returns a versioned JSON error with exit 2 if the store or cursor cannot be read.

### Status and trigger traces

`slimemold status --json` lists the 50 most recently active triggers, their first observation times and action IDs. Use `--limit 1..200` to change the number of triggers. The agent list covers targets observed in history and includes the latest action time and most recent known trigger for each. Live session and activity fields are null with a warning while Bellhop lacks a side-effect-free inventory command.

`slimemold trace <trigger-id> --json` shows that trigger's observations oldest first across all runs. The IDs match the log. Scheduled slots report kind `schedule` and sent nudges report kind `idle`, both with source `clock`. A sent nudge with no recorded receipt returns a null Callboard link list and a warning. A poll finding sent to a worker carries its `worker` and its Bellhop `key` in place of a target and a Callboard message, and is linked to the Bellhop message by that key. An unrecognized trigger type has null kind and source. An unknown ID returns `trigger_not_found` with exit 2. If its only rows are damaged, the code is `trigger_unreadable`.

Trace looks up exact message IDs and request keys in the current and previous Bellhop and Callboard JSONL traces. It uses Bellhop's state under `XDG_STATE_HOME` and Callboard's data under `XDG_DATA_HOME`, with their usual home-directory defaults. The `--state-dir` option selects Slime Mold history only. The session list retains IDs confirmed by the clock or a matched ring even when the launch prompt ID is unavailable. The warning identifies incomplete evidence. A missing file, or evidence that has fallen outside the retained traces, can leave a link list null with a warning. A successful result with no recorded references has an empty list. A launch request can carry a cause even when no keyed Bellhop message appears in its retained trace.

## Health

`slimemold health --json` prints the [health report](health-contract.md) from the run history and restart journal. Its separate `leftover_sessions` observation reports recorded launches that outlive their recorded end or have no matching binding or verified dispatch attempt. A finish receipt is not proof of process exit. Unverifiable dispatch evidence or a store change during sampling makes coverage partial and withholds leftover alerts.

An unpinned start with relevant live evidence withholds alerts for the 120-second startup grace, measured from the newest relevant recorded start. After that, a lone Codex server with the exact launch key can follow the usual leftover rules if the evidence is otherwise consistent. A launcher root alone is not a finding, and an unrelated incomplete launch still withholds sends. A launch whose records agree with its process pins also follows the usual rules after a recorded readiness failure or when a pending exchange reaches its saved deadline. Health is read-only: it records neither a failure nor an exit and does not retry the start.

- **Jobs.** `clock-tick` and `clock-nudge`, each expected every 300 seconds. Only runs the clock service made count; a `tick` or `nudge` someone applied by hand is not the scheduled job.
- **Healthy** means a run finished with exit 0 within the last two intervals and, for `clock-tick`, launchd's last exit status is 0 when it is known. `reason` says which of these failed.
- **`last_run_at`, `last_success_at` and `last_error`** are the latest known, however old. **`failed_runs`** lists the runs that ended non-zero in the last 24 hours, including one that started before them, so a later success does not hide an earlier failure. The error text is the first error the run reported, or its exit status.
- **Gaps.** `unobserved_slots` lists, for each job, the times in the last 24 hours when neither a run start nor a pause was observed. It counts gaps between observations and since the last one, once the following run was also due. A pause observation accounts for only the invocation that saw it. Gaps without observations remain unknown, including when the watchdog boots out the clock. `missed_slots` stays empty for the clock jobs.
- **Restart misses.** `restart_misses` lists issued restarts still in the pending journal after their 30-minute recovery window, with the steward, scheduled time and recovery deadline. A fired entry supersedes the pending one. A clock pause during the slot or recovery, or a pause check that cannot allow work now, withholds evidence rather than counting a miss. These observations do not change clock job health or the command's exit status.
- **Latest hold.** `latest_pause` names the most recent applied hold in the last 24 hours, distinguishing a confirmed pause marker from unavailable marker evidence. It does not say whether the clock is paused now.
- **Unfinished runs** are never given an exit status. One that is older than a tick may take, or was followed by another run, appears in `warnings` as "no finish observed".
- **launchd.** `launchd_last_exit` is launchd's last exit status for the LaunchAgent that runs the clock (the discovered installation or an explicit `--launchd-label`), on `clock-tick` only. That status is the wrapper's, which returns the tick's status after the nudge has run. It is reported only when it can be matched to the latest recorded tick: launchd says the LaunchAgent is not running (any other state, or none, counts as unknown), that tick and every service run recorded after it have finished, no pause was observed since that tick began, and the status equals the tick's own exit status. Otherwise it is left out with a warning that says why, and that names the status when it contradicts the recorded tick, since a wrapper invocation that left no record cannot be told from one that did. It is also left out when `launchctl` has no answer.

`status` is `"ok"` whenever the report could be produced. `warnings` names evidence that was missing, withheld or unreadable, and also warns when `[antigravity]` is configured in the launcher file and something other than a valid symlink to `fleet_root` stands at `<Antigravity home>/<name of fleet_root>`. The exit status is 0 when every job is healthy and 1 when one is not; both come with a full document. When the history cannot be reached or read, or has a schema this build does not know, the command prints `status: "error"` with an `error` object (`code`, `message`) and no `jobs`, and exits 2. A history that is confirmed absent is not an error: both jobs are reported unhealthy, with a warning.

A slot with no issued restart and a pause with no service observations cannot be inferred from a history gap.

## Self-check

`slimemold selfcheck --json` prints the self-check document from the [health contract](health-contract.md): whether this install can do its work. It runs in seconds, changes nothing, and sends no message. It exits 0 when every check passes and 1 when one fails; a check that could not be carried out fails, with the reason in its `message`.

| Check | Passes when |
|---|---|
| `binary_starts` | The command started |
| `config_parses` | The sync config, the service policy in `/etc/slimemold/clock.toml` and an installed `recipients.toml` load, and a policy without a list has that file |
| `store_opens` | The run history is a regular file (not a symlink, which the writer refuses too) that this user can read and write, in a directory it can write, and it is a rollback-journal SQLite database that opens read-only with a schema this build knows. The check never opens it for writing, switches its mode or creates a file beside it: a history left with an unfinished write fails the check and is left exactly as found, for the next clock run to recover, while a write that is merely in progress does not fail it. A database in write-ahead-log mode, which Slime Mold never creates, is refused unopened. With no history yet, it passes when the state directory, or the nearest directory that exists above it, lets one be created |
| `jobs_loaded` | launchd reports the clock's LaunchAgent loaded (the discovered installation or an explicit `--launchd-label`), or explicitly reports it missing while a marker is confirmed present in a protected directory. An unsafe directory or a launchd error cannot explain an unloaded job |

A listed agent or a loaded LaunchAgent is not proof that a message reaches anyone; nothing here tests delivery.

## Nudge

Between scheduled events a team of agents can go quiet with work left: a pull request merged, a check finished, and nobody was told. `slimemold nudge` covers that. Run it after each tick, with the same `--as-clock` and `--apply` flags. It reads `[nudge]` from the sync config:

```toml
[nudge]
members = ["example", "other"]
idle_minutes = 15
max_backoff_minutes = 240
```

When every member has been idle for `idle_minutes`, it sends one Callboard DM to the next member in rotation, asking it to check the shared work and pull in the others if there is something to do. After a nudge it waits twice as long before the next one, up to `max_backoff_minutes`, and starts over as soon as a member other than the nudged one becomes active. It never nudges while a member's restart slot is in its window or recovery time, and passes over a member whose tmux session has a client attached, nudging the next one in rotation; when every member has one it sends nothing and the event's `status` is `attached` (class `skipped` in `slimemold log`). It also passes over a member that [waits for its provider](#when-a-provider-runs-out) and names it in `waiting_for_provider`; when nobody is left because of one, the `status` is `provider-out`, also `skipped`. When the bindings cannot be read to tell, every member counts as not attached and the event carries `attached_unknown` with the reason. It shares the tick's lock, and keeps its state in `nudge.json` in the clock's state directory. If the configured schedule contains invalid rows, both preview and apply report the line errors and leave the rotation in place. Without a `[nudge]` table it does nothing.

Each run prints one `nudge` event with `status`, `target` and `apply`. `sent` means two things. In a preview (`apply` is false) a target was chosen and nothing was sent. In an applied run Callboard's command for the DM answered with success, and `message` is that DM's ID, or `null` when the answer carried none. In neither case does it say that the recipient received, read or acted on the nudge.

### Unreached direct messages

On its five-minute `nudge --as-clock --apply` run, the clock checks Callboard for direct messages from the last 24 hours whose ring never reached its recipient. This works without an idle `[nudge]` or GitHub poll config. Only configured permanent agents on both the [recipient list](#the-recipient-list) and the administrator’s list can be woken, and only if Callboard routes the handle to that same agent and Bellhop shows it is stopped. The clock rechecks the message, the recipient's route and away status, the binding, both lists, the pause marker and the restart window. A pending restart with a recorded old session holds a wake even outside its window. A message sent with `--no-ping` or held because the agent was away does not qualify. A message already shown in a session's last seconds but not acted on is outside this check.

Each wake uses `bellhop send --wake` with a message ID and `callboard read <id>`, never the original text. Multiple waiting messages share one wake; the pointer directs the recipient to the inbox for the others. The clock durably records their IDs in `dm-recovery.json` in the clock state directory before asking Bellhop, so a failed start, lost reply or crash cannot cause a retry. The ledger prunes old attempts and refuses new ones if it fills up. The clock log and, if enabled, daily digest report explicit refusals and unknown replies. A command that accepts a wake may still fail later while the session is starting; this check does not follow it to readiness or wake agents whose last launch failed. No separate alert is sent.

Each scan reads up to four pages within a 45-second recovery budget for service calls. If it hits the page limit, it logs that and can act on listed messages. An unavailable or unreadable source, including an older Callboard without the command, prevents further wakes in that pass and is logged without stopping the rest of the clock. An agent whose own Bellhop record is not recognized is logged and skipped; the pass goes on with the others. To roll back, run the previous Slime Mold build with the same config and state; move [an installed `recipients.toml`](#rolling-back-past-an-installed-recipientstoml) back first. It ignores the recovery ledger; keep the ledger so a later upgrade remembers recent attempts.

## Alerts

The clock can tell a person when one of its own runs fails. Alerting is off until `alerts.toml` exists beside the sync config (`~/.config/slimemold/alerts.toml` for the clock service; write it by hand or [install it from the definitions repository](#installing-clock-rules)), holding one key:

```toml
room = "alerts"
```

`room` is the destination. By default the clock uses [stagedoor](https://github.com/nielsmadan/stagedoor) from the service's `PATH`. To use another sender, set `SLIMEMOLD_ALERT_COMMAND` under the installed LaunchAgent's `EnvironmentVariables` to the absolute path of an executable. Set the same variable in the shell for an interactive `poll --apply` to use that sender. The command is a path, not a shell string; Slime Mold invokes it as `COMMAND send <room> --from slimemold --key <key> --json`, with the message on standard input. The sender must deduplicate repeated keys and report success with exit 0 and `{"ok": true}` on standard output. Failed-run, subscription and leftover alerts, the digest, and the poll's room messages share this transport. An invalid command path leaves room notices pending without spending a retry. The poll reports `send-blocked` and exits 1 if a room notice is blocked, but still sends Callboard DMs and checks their receipts. Older builds still use stagedoor; before rolling one back, confirm it is safe for the configured destinations, or disable those sends first.

After each `nudge` the clock service runs, it reads the run history for service runs that finished with a non-zero exit since the last one it alerted on and sends one message per failed run: the job, its exit status, when it finished and the error it recorded. A history row it cannot read is reported the same way, since a failed run may be behind it, and so is a failed finish whose start row is unreadable or gone. Each message has one key for good, `slimemold-run-<run id>` or `slimemold-history-row-<seq>`, so a send whose answer was lost can be repeated under the same key without a second message. The clock attempts up to three messages per nudge, stopping sooner if the time budget runs out. The next nudge resumes from the first unsent alert. A session ended by force during a shutdown is reported the same way, from its `cycle-forced` event: see [With `--force`](#with---force). Idle side sessions and forks that could not be ended after three tries (`stuck`) or whose state file is unreadable (`ledger-unreadable`) are reported from their `attached-idle` events (ordinary `ended` and `unclear` notices go only into the [daily digest](#daily-digest)): see [Ending idle side sessions and forks](#ending-idle-side-sessions-and-forks).

Turning alerts on never reports old failures: the first run after the file appears notes where the history ends. Removing the file forgets that position, so what fails while alerts are off is not reported when they come back. A subscription whose figure is still [unknown](#subscription-pacing) can alert on the first run.

A send is stopped, with everything it started, after at most 10 seconds. A send that fails or is stopped is reported as an `alert` error event on stderr and tried again at the next run under the same key; it never changes the exit status of the `nudge`. Two answers are final when the sender returns an `error` object with `permanent: true`: an error `code` of `send_failed` is reported once as an `alert` event with status `undeliverable`, and `send_uncertain`, where the message may or may not have arrived, with status `uncertain`; each names its key, and the clock goes on to the next. Every other failure leaves the alert waiting: an unknown room, so correcting the room delivers it, and a `send_failed` that is not permanent, such as a rate limit. Only one run of the clock sends alerts at a time; a second one leaves them to the next run. How far it got is kept in `alerts.json` in the clock's state directory. If that file is damaged (not valid JSON or not a position), the clock sends one alert saying so and that failures from just before may be missing, then resets the file to the newest history row; if the send fails, the file stays as it is and the next run retries under the same key. An I/O error reading the file still stops with the same error event and leaves the file alone.

The file is separate from the sync config so that an older build, which refuses keys it does not know there, keeps working after a rollback. A clock that is not running at all sends nothing: that is for the watchdog and whoever watches the health document.

### Copies for agents

The room reaches a person. To have agents notice a fault too, put `alert-copies.toml` beside `alerts.toml` (write it by hand or [install it from the definitions repository](#installing-clock-rules)):

```toml
agents = ["alder"]
```

Each named agent then gets a Callboard direct message from `slimemold-clock` with the text and the key of every alert the clock sends to a room about itself: failed clock runs and unreadable history rows, sessions ended by force, stuck idle side-session alerts and unreadable idle-session state, [leftover sessions](#leftover-sessions) and their coverage, a [fleet start](#starting-the-fleet-again) that did not bring every agent back, and the poll not reaching GitHub. Pull requests that wait for the maintainer, the daily digest, ordinary ended or unclear idle side-session notices (which go only to the daily digest), and the report of a start that succeeded are not copied. The deploy watchdog sends its alerts through its own command, so those are not copied either. Without the file, or with `agents = []`, Callboard is not called for this. The file only adds copies: an alert whose room is not set up (`alerts.toml`, or `alerts_room` of the [poll](#github-poll) for its outage) is not copied either. `sync` warns when the file cannot be read or names an agent who is not on the recipient list.

- **After everything else.** A run sends its copies last, when its result is in the run history and its room messages are out, so a Callboard that fails or hangs changes neither. It starts no copy later than 20 seconds after it began copying, and one call may take 12. If the time runs out, one event with status `out-of-time` gives the number of copies `waiting`; those go out later only if their alert still waits for the room.
- **Also when the room is down.** A run copies every alert that waits for the room, not only the one the room's sender refused. Leftover sessions are looked for only when nothing waits before them, so with the room down their copies wait too.
- **Once per key and agent.** The clock notes the key in `alert-copies.json` in its state directory before it sends, and remembers it for 90 days. A copy that times out or whose answer is lost may have arrived, so it is not sent again (`error`). If Callboard plainly refused it or could not be started, nothing arrived and the note is taken back (`refused`): the copy, too, goes out later only if its alert still waits for the room, since the clock keeps no queue of copies. If the file is damaged, no copy is sent and it is left for repair.
- **At most 6 per agent in any 6 hours,** whatever the number of alerts, runs or keys. The sixth says until when further alerts go to the room only; those are `limit`.
- **Who may get one.** An agent must be on the [recipient list](#the-recipient-list) and on the administrator's list where the policy has one. Another name is reported with status `recipient-removed` and gets nothing. While starts are paused no copy is sent (`paused`). If the policy, the sync config or the recipient list cannot be read, nobody gets a copy. A `poll --apply` you run by hand sends its copies as you, not as the clock, and like its other messages they follow the recipient list alone.
- **Without a ring** where a ring could open a second session or none: for an agent that [waits for its provider](#when-a-provider-runs-out), one close to its scheduled restart, one whose earlier restart is unfinished, one that is not running while a [fleet start](#starting-the-fleet-again) is unfinished, and for everyone when the schedule cannot be read (`schedule-unreadable`) or Bellhop cannot be asked during such a start (`bellhop-unavailable`). The agent finds the copy in its inbox.
- **When Callboard or Bellhop is the fault.** With Callboard down there is no copy, only the event on stderr and the message in the room. With Bellhop down, Callboard stores the copy without ringing and the event says `not-woken`; once Bellhop is back, the [recovery of direct messages](#unreached-direct-messages) can still wake the agent for it.

Every problem is an `alert-copy` event on stderr with one of the statuses above (`limit`, `paused` and `recipient-removed` once per agent and run, with the number of copies `waiting`), except in a `cycle start` run by hand, which says it in words.

**Rolling back.** The setting is its own file because an older build refuses `alerts.toml` with a key it does not know, which would silence the room. An older build ignores `alert-copies.toml`, `alert-copies.json` and `alert-copies.lock`, and the room keeps getting its alerts, so the clock needs no preparation. Its rules install, however, refuses a commit that holds the file (`refused rules entry`) or a manifest that lists it (`unknown managed files in manifest`), without changing anything. To keep rules installable there, before rolling back remove the file from the repository and beside the sync config, then sync that commit once on this build, until it reports `alert-copies.toml: forgotten`.

### Leftover sessions

To also send alerts on verified leftover sessions, place `leftover-alerts.toml` beside `alerts.toml` (write it by hand or [install it from the definitions repository](#installing-clock-rules)):

```toml
enabled = true
```

This uses the same room and three-message budget. Failed-run and history alerts go first. After the service nudge, the clock gives the inventory reader up to five seconds within the alert step's time budget. It rechecks the pause policy before each leftover send and sends nothing for a partial or unavailable inventory. An alert identifies the launch and why it was flagged; it never stops a process or changes health.

The leftover-session scan runs in the alert pass, after the nudge's run-finish record is written, and a failure of that pass is only logged. A nudge that exited 0 is therefore no evidence that a scan happened; check the alert errors and the coverage state.

An existing finding can be reported when enabled. Each launch has one key even if its reason changes or it remains listed for days. Confirmed sends and permanent outcomes are kept in `leftover-alerts.json`, separate from the failed-run cursor. If a send fails without a permanent outcome, or the local index is lost, a still-verified launch can be retried under the same key for the sender to deduplicate. A damaged or full leftover index withholds new leftover alerts and leaves the index alone; failed-run alerts still go out. Removing the opt-in file stops these alerts without forgetting keys. Older builds ignore both new files.

A `finish_requested` worker whose processes all still run and match its launch without an end record is no longer treated as incomplete. It becomes a `finished` finding six hours after its acceptance time, or after its launch start and readiness deadline when it was dropped; before then it produces neither a finding nor an issue. Its alert names the worker, task, lead, and `slimemold spore close <finish receipt>` when available. `leftover-alerts.json` stores no finding reasons, so an older build still reads it and simply reports such workers as `dispatch_exit_unverified` again.

### Leftover-session coverage

When individual leftover alerts are enabled, `leftover-coverage-alerts.toml` beside `alerts.toml` (written by hand or [installed from the definitions repository](#installing-clock-rules)) can separately opt in to a coverage notice:

```toml
enabled = true
```

On enabled service nudges, a sequence of partial or unavailable inventories can send one coverage notice after four hours. The notice names the latest status and issue codes, not individual leftovers. A scanner failure or timeout counts as unavailable. A skipped scan is not an observation: a gap longer than 15 minutes or a clock that goes backward restarts the four-hour count on the next incomplete scan. The notice uses the same room, lock, time limit and batch as the other alerts; failed-run and history alerts go first. The clock checks the pause policy again before sending.

Only a complete inventory rearms the notice. The clock keeps the first and latest counted observations, one retry key and its outcome in `leftover-coverage-alerts.json`, separate from the individual alert keys. A gap does not change the key or rearm a settled notice. A failed send retries under that key when an incomplete scan still qualifies. Success and permanent outcomes settle the notice until coverage is complete. A damaged state file withholds coverage notices and is left for repair; it does not block individual alerts. Turning either opt-in off stops coverage notices without forgetting their state. Older builds ignore both coverage files.

## Machine resources

Schedule `slimemold resources sample` as a separate user job **every 60 seconds** on macOS. Run it as the fleet's account. A successful invocation is silent. Overlapping invocations skip the reading. The minute job continues measuring while starts are paused. Enable the job only after installing a version that provides the command, and unload it before reverting to an older version.

```sh
slimemold resources sample --json
slimemold resources status --json
slimemold resources status --finding FINDING --json
slimemold resources history --limit 30 --json
slimemold resources history --pid 1234 --since 1800000000 --json
```

The sampler keeps its own private database under the clock state directory's `resources/`. Use `--state-dir DIR` on these commands to isolate the readings. The report dates each sample and lists coverage issues. Inspect the boot and start timestamp alongside a PID when comparing readings. CPU is measured in fractions of a core using cumulative CPU time. Resident memory is measured in bytes. Memory pressure and file-table usage describe the machine as a whole. Process detail depends on what the service account can observe. A listed local PID that has already exited (`ESRCH`) at lookup does not make the local inventory partial (`local_inventory_partial`); other lookup errors, sampling timeouts, and PIDs now belonging to another user still do. A `live` or `finish_requested` dispatch attempt whose recorded process lifetimes are all gone is settled for the ownership reading (no owner and no `dispatch_live_unverified`), while partial survival remains an issue.

When memory pressure is `warning` or `critical` on macOS, the sampler also runs `/usr/bin/top -l 1 -o mem -n 10 -stats pid,command,mem,cmprs` with a four-second deadline to record the machine's largest processes by memory footprint across all users (`memory_processes`, holding PID, process name, memory footprint and compressed memory only—never arguments or environment). It is skipped while pressure is `normal` or `unknown`. If `top` fails or times out, the ordinary reading is still recorded and `memory_processes_unavailable` is added to `issues`. Memory-pressure readings and findings in `status` and `history` carry these top processes (or note when they were unavailable); monitor wakes omit process names and point to `status --finding` for the details (noting only when top processes were unavailable). The field is an additive JSON entry in schema version 1, so older builds still read stores written by this version.

A sustained process or verified session using 80% of a core for ten minutes opens a CPU finding. Warning memory pressure for five minutes or two critical readings opens a memory finding. A counter reaching 80% of a known limit for five minutes opens a counter finding. A reboot, sleep or a sampling gap interrupts the timing evidence. The report distinguishes ownership verified in this scan from ownership observed before a process reparented.

To wake a resource monitor for findings, define its agent, put it on the service policy’s list and the [recipient list](#the-recipient-list), and create `~/.config/slimemold/resources.toml` (write it by hand or [install it from the definitions repository](#installing-clock-rules)):

```toml
monitor = "resource-keeper"
```

An applied service nudge checks for findings and missing readings. It verifies the recipient and pause policy before sending. Samples are stored with or without this file.

Inspect a suspect's descriptors and sockets with `slimemold resources inspect --boot UUID --pid PID --started-us MICROSECONDS --json`, using the identity from its reading. The report names any available per-process descriptor limit.

The monitor asks a live owner about the work. When the owner gives an expected finish time, the monitor schedules a recheck with `slimemold resources defer FINDING --until UNIX_TIME`. A successor can run `slimemold resources adopt FINDING` directly from its bound session to claim the case. A pending result with `case_busy` gives the caller a retry time. Retry then to persist the requested operation. The monitor can use `slimemold resources follow FINDING` to recheck the evidence. Case actions always use the installed service account's clock state and bindings. An alternate `--state-dir` or `XDG_STATE_HOME` is for isolated sampling and reports.

To authorize the monitor to stop eligible workloads, the administrator provisions `/etc/slimemold/resource-cleanup.toml` as a root-owned regular file writable only by root. The file accepts only the `monitor` key and must name the same agent as the wake configuration. A missing file, wrong owner or unsafe permissions withholds stop authority. Sampling, notification and investigation remain available.

Only a verified exclusive workload of an ended fleet session is eligible for a stop. Its own CPU use must stay over the line for 20 continuous minutes, including ten minutes of verified absence. For each stop, the monitor classifies the exact workload and supplies `--disposition exclusive --evidence REF`. Use `run:<member nonce>` from the matched launch record or `dispatch:<attempt ID or receipt>` from its verified-ended dispatch. These identifiers use 32 lowercase hexadecimal digits. A Callboard message can document an exclusion or adoption. It rechecks adoption and exclusions before each action, including any escalation after the 30-second graceful exit period. A partial inventory, ambiguous ownership, missing lifetime identity or missing evidence leaves a case open for investigation.

For a dispatched Codex job whose native session has yet to register, its supervisor can record an exclusive direct child before it detaches. Start `slimemold resources register-exclusive --boot BOOT --pid PID --started-us USEC --json` directly from that supervisor, using the observed child generation. Keep the returned run reference. Follow-up requires matching dispatch and launch records, confirmed exit of the supervisor and original launch, and the same CPU, ownership and exclusion checks.

### Disk space

Each reading records two figures for one volume, shown under `latest.disk` in `status` and in `history`:

- `free_bytes`: space that can be written at once (`statvfs`).
- `available_bytes`: free space plus what macOS says it can release for important use, such as local snapshots and caches. It includes `free_bytes`; never add the two. `available_source` is `macos_important`, or `statvfs` where both numbers are equal.

macOS can refuse the second figure, for example inside a sandbox or on some external volumes. Then `available_known` is `false`, `available_bytes` repeats the free space, and `issues` lists `disk_available_unknown`. Free space is still judged; the available limits never report a shortage from such a reading, and a build capacity that depends on them is `null`.

Both matter: a volume with plenty available can still run out of free space when something writes faster than macOS releases it. An optional `[disk]` table in `resources.toml` sets the limits. `monitor` stays required; every disk setting is optional:

```toml
monitor = "resource-keeper"

[disk]
path = "/"                   # any path on the volume; default "/"
available_warning_gib = 100
free_floor_gib = 15          # at or below available_warning_gib and the first stop_free_gib
window_seconds = 300         # default 300, at most 86400

[[disk.build_tiers]]         # one build at a time
start_free_gib = 30
stop_free_gib = 20
start_available_gib = 120
stop_available_gib = 100

[[disk.build_tiers]]         # a second build beside it
start_free_gib = 60
stop_free_gib = 40
start_available_gib = 200
stop_available_gib = 160
```

A value equal to its limit is healthy. Free space below `free_floor_gib` opens a critical `disk` finding on the first reading. Available space below `available_warning_gib` opens a warning after `window_seconds`. Two healthy readings in a row resolve either. When only the available figure is missing, free space alone decides whether a fall below the floor is over. An open finding survives failed readings or a missing available figure for up to 15 minutes, then closes as `unknown`.

Each fall below the floor wakes the monitor, also when low available space keeps the same finding open in between, but critical disk space wakes it at most once an hour. If free space is still below the floor when that hour ends, the wake follows then.

While a limit is crossed, `severity` is `critical` or `warning` and `reason` is `free_floor` or `available_low`. `breach` keeps the last of these when the reading is healthy again or the finding has closed; `reason` of a closed finding says why it closed.

A failed probe adds `disk_unavailable` to `issues`; each of the two figures has two seconds to answer. An invalid `resources.toml` adds `disk_policy_unavailable` and skips the disk figures. The rest of the reading is still stored. An invalid `[disk]` table does not stop the monitor's wakes, and it hears of a gap that lasts.

`slimemold resources disk` reads the volume now, without the stored history, and applies the same table. It only reads and never frees space. `--config FILE` tries another file. `--json` prints one object with both figures, `severity`, `reason`, `thresholds`, `max_builds_to_start` and `max_builds_to_keep_running`. The last two are totals that include the builds already running. What is not configured is `null` (`history` leaves those fields out). `valid` is `false` when the reading or the configuration failed, and `reason` is then `disk_unavailable` or `disk_policy_unavailable`. `severity` describes this one reading, so a warning shows at once.

Tier *k* holds the limits for *k* builds at the same time. Each start limit must be at least its stop limit, and no limit may decrease from one tier to the next. Both free and available space must reach a tier's limits. The number of tiers is also the most builds the gate ever allows. Build scripts ask for an answer through the exit code:

```sh
slimemold resources disk --check-start --running 1   # one build runs; may another start?
slimemold resources disk --check-running --slot 2    # may the second build go on?
```

`--running` counts the builds already running (default 0). `--slot` is this build's priority (default 1); the highest slot yields first and slot 1 last, but slot 1 also stops below the first tier's stop limits. The command reserves nothing: let one build at a time check and start, and renumber the slots when a build ends.

| Exit code | Meaning | A build waiting to start | A running build |
|---|---|---|---|
| 0 | enough space | starts | goes on |
| 75 | not enough space, or more builds than tiers | waits | stops |
| 1 or any other | no answer: the reading or configuration failed, macOS gave no available figure and it matters, or no `build_tiers` are set | waits | goes on |

Never stop an active build because a reading failed.

The disk fields are additive, so older Slime Mold versions still read the stored history. They refuse a `resources.toml` with a `[disk]` table: before going back to one, remove the table, also in the definitions repository if the file is installed from there.

## Project standards

`slimemold standards` runs one configured check command, dates and stores what it finds, accepts judged results from an agent, and prints the whole table as plain text or versioned JSON. Slime Mold knows no standard, project or kind by name; everything comes from the configured command. Put `standards.toml` beside the sync config, by hand or by [installing it from the definitions repository](#installing-clock-rules):

```toml
command = ["/usr/local/bin/check-standards"]
stale_after_days = 8
timeout_seconds = 120
```

`command` is a non-empty list of printable strings whose first element is an absolute program path (no `..`). `stale_after_days` (1–3650, default `8`) marks how old a result may be before it is considered stale; `timeout_seconds` (1–1800, default `120`) bounds the command's runtime. A dangling `standards.toml` link is reported as unreadable rather than unconfigured.

Commands:

```sh
slimemold standards
slimemold standards --json
slimemold standards check
slimemold standards record --project widget --standard docs --status differs --detail "quickstart outdated"
```

- `slimemold standards` and `slimemold standards --json` are read-only and never wait for a running check. Without `standards.toml`, both exit 0 with empty `standards` and `projects` lists and one problem. Every project carries one result per standard in the order of `standards` (`follows`, `differs`, `exception`, `not_applicable`, or `unchecked`).
- `slimemold standards check` runs the configured command (inheriting the caller's environment) with a bounded stdout limit (4 MiB) and timeout, validates the JSON shape and printable text strictly, and merges the result into `standards.json` in the clock state directory. A second concurrent `standards check` is refused immediately without touching stored state. A failed, timed-out, or invalid run changes no stored result and records a problem until a later run succeeds. A partial answer (non-empty `problems`) keeps old results, exceptions, and dates for missing projects and omitted standards; a complete run drops unlisted projects and standards. Exceptions come from the command and override `differs` (including judged `differs`), never `follows`, `not_applicable`, or `unchecked`.
- `slimemold standards record` stores a judged result (`follows` or `differs`, optional `--detail`) with its Unix timestamp. It is refused for unknown projects or standards, non-judged standards, and standards that do not apply to the project. It takes only the brief store lock so it can succeed while a check command is running. Judged results survive later check runs while the standard stays `judged` and are dropped when it stops being `judged`.

The configured check command prints one JSON object on stdout:

```json
{
  "schema_version": 1,
  "standards": [
    {"id": "lint", "title": "Lint", "kinds": ["all"], "description": "Repository passes linter.", "judged": false}
  ],
  "projects": [
    {
      "name": "widget",
      "repo": "acme/widget",
      "owner": "team-alpha",
      "kinds": ["all", "lib"],
      "results": {"lint": {"follows": false, "detail": "missing linter config"}},
      "exceptions": {"lint": "temporary waiver"}
    }
  ],
  "problems": []
}
```

`slimemold standards --json` prints:

```json
{
  "schema_version": 1,
  "generated_at": 1798308000,
  "stale_after_days": 8,
  "checked_at": 1798307000,
  "standards": [
    {"id": "lint", "title": "Lint", "kinds": ["all"], "description": "Repository passes linter.", "judged": false}
  ],
  "projects": [
    {
      "name": "widget",
      "repo": "acme/widget",
      "owner": "team-alpha",
      "kinds": ["all", "lib"],
      "results": [
        {"standard": "lint", "status": "exception", "checked_at": 1798307000, "detail": "missing linter config", "reason": "temporary waiver"}
      ]
    }
  ],
  "problems": []
}
```

The clock does not run `standards check` on its own. Older builds ignore `standards.json`, `standards-check.lock` and `standards-store.lock`, while their rules installer refuses a commit or manifest containing `standards.toml`. If you need rules installs to keep working after rolling back to an older build, remove `rules/standards.toml` from the definitions repository, delete the installed link beside the sync config, and run `slimemold sync --rules-commit` so it is `forgotten` before rolling back.

## Daily token usage

Slime Mold can maintain a saved, sanitized daily token-usage report covering at most the trailing 30 closed calendar days, and serve it read-only as versioned JSON. Nothing is read by default: it is off until `usage.toml` exists beside the sync config, written by hand or [installed from the definitions repository](#installing-clock-rules):

```toml
at = "00:30"
zone = "Europe/Berlin"

[roots]
claude = "~/stores/claude/projects"
codex = "~/stores/codex-home"
pi = "~/stores/pi/sessions"
antigravity = "~/stores/antigravity-app-data"

[agent_groups]
sample-lead = "ops"
```

`at` (`HH:MM`) is the local time in `zone` (default `UTC`) from which the day's refresh of yesterday's closed calendar day is due. Optional `recheck_at` (`HH:MM`, strictly later than `at`, in the same `zone`, off by default) schedules one later refresh of that same closed day so an early snapshot can be replaced with later-arriving data. `[roots]` maps each configured harness (`antigravity`, `claude`, `codex`, `pi`) to an absolute path or non-empty list of absolute paths (paths starting with `~/` expand against the account home). For Codex, pass the Codex home directory, not its `sessions` subdirectory. Other optional keys are `paused` (boolean, default `false`), `timeout_seconds` (1–1800, default `300`), `max_output_bytes` (1 MiB–512 MiB, default 256 MiB), and `ringleader` (command name, `~/…`, or absolute path, default `"rl"`). The optional `[agent_groups]` table maps exact agent names to printable display labels that `usage report` shows in place of the folder, computed when the saved report is read: an entry applies only to rows already attributed to that exact agent, wins over its folder, and never changes the saved report, the attribution or the agent's definition or layout. Keys are agent names other than a reserved worker handle; a label is a non-empty string without surrounding space, at most 64 characters, printable, and neither the reserved `spore` label nor a worker handle (`spore-<32 hex>`). Any other key, label or shape reports the config unreadable. A dangling `usage.toml` link is reported as unreadable rather than unconfigured.

On an applied service tick (`slimemold tick --as-clock --apply`) at or after `at` in `zone`, Slime Mold starts a refresh if yesterday is missing from the report or its saved coverage has a source gap. When `recheck_at` is set, ticks at or after `recheck_at` start one later refresh of yesterday unless a clean refresh for that day and `zone` already started at or after `recheck_at` (including a missed early slot whose first clean read started after `recheck_at`, or an explicit same-day `usage refresh`). A clean later read replaces the early snapshot (even if the clean total is lower). If the early slot's attempts were exhausted, the later slot still gets its own bounded retry budget once at least an hour has passed since the last scheduled attempt for that day; if the later read fails or hits a source gap, the saved report keeps any earlier clean harness figures and the clock retries hourly up to three times before stopping without discarding the earlier snapshot. Repeated local times across a DST fall-back are not read twice, and missed days are never caught up on later dates. It runs `slimemold usage refresh --as-clock` in a detached process so a large export cannot delay the tick. The `usage.lock` file allows one refresh at a time. The clock waits an hour between scheduled attempts for the same day (including across the `recheck_at` boundary) and makes at most three per slot per day.

Run a refresh by hand or read the saved report:

```sh
slimemold usage refresh --json
slimemold usage refresh --day 2026-03-29 --json
slimemold usage report --json
slimemold usage report --as-clock --json
```

`usage refresh` requires Ringleader (`rl` with `rl usage daily`). Without Ringleader installed, it reports that `rl` is missing and leaves any existing saved report untouched. It invokes `rl usage daily` once for one closed day (no backfill), lets Ringleader apply its own exclusion list without passing `--exclude-id`, discards `rl` stderr, enforces time and output bounds, attributes sessions strictly by joining `(harness, native session ID)` against Slime Mold's own `launches/`, `attached-sessions/`, `child-runs/` and `dispatch.sqlite3` records (never inferring from folders), aggregates non-overlapping counts without adding Codex cumulative snapshots, and atomically replaces `usage-report.json`. No session ID, path, `rl` stderr, or error text enters the report, logs, or history.

A positive `source_changed` or `source_unavailable` gap count marks that harness's read incomplete. If an earlier read of the same harness and day had no source gap, the report keeps its rows and coverage regardless of the new token total. If both reads had source gaps, the report uses the latest coverage and keeps the rows with the higher total. A new read with no source gap replaces the saved rows and coverage. The clock retries only yesterday.

`usage report` is strictly read-only: it never starts a scan, never invokes `rl`, and never writes state. Each row includes its `group` (`"spore"` for dispatched workers; for a permanent agent, the label `[agent_groups]` sets for that exact agent name, else the agent's folder under `agents_dir` when readable) and its list-price `cost` from Ringleader when present. A missing, stale, paused, unconfigured, or unreadable report is an explicit visible state, never zeros. See [the daily token-usage report schema](usage-report-schema.md) for the complete JSON contract.

Older builds ignore `usage.toml`, `usage-report.json`, `usage-report.unreadable.json`, `usage-refresh.json` and `usage.lock`, but their rules installer refuses any commit holding `rules/usage.toml` (`refused rules entry`) and any manifest listing `usage.toml` (`unknown managed files in manifest`). If you need rules installs to keep working after rolling back to an older build, remove `rules/usage.toml` from the definitions repository, delete the installed link beside the sync config, and run `slimemold sync --rules-commit` so it is `forgotten` before rolling back. A build that reads `usage.toml` but predates `[agent_groups]` rejects the unknown key, so `usage report` reads `unreadable` while the table is in the file. Install the table only with a build that reads it, and remove `[agent_groups]` from `rules/usage.toml`, re-sync, and only then roll back past that parser.

## Cleanup

`slimemold cleanup` removes finished Git worktrees and build output that a tool can make again. It follows fixed rules and asks no model. Whatever it cannot prove safe to delete, it keeps and lists with the reason and the space it takes. It is off until `cleanup.toml` exists beside the sync config, written by hand or [installed from the definitions repository](#installing-clock-rules):

```toml
mode = "dry_run"
at = "04:30"
zone = "Europe/Berlin"

work_roots = ["/srv/agents/work"]
clone_roots = ["/srv/agents/clones"]
scratch_roots = ["/srv/agents/scratch"]
worktree_min_age_hours = 24
scratch_min_age_hours = 48

[[exact_targets]]
path = "/srv/agents/old-build/target"
dev = 16777234
ino = 123456
kind = "cargo_target"
```

| Key | Meaning |
|---|---|
| `mode` | `dry_run` (default) only lists. `apply` allows deleting. |
| `at`, `zone` | daily local time (`HH:MM`) and IANA time zone (default `UTC`) of the clock's run. Without `at` the clock starts none. |
| `work_roots` | folders searched for linked worktrees. Needs `clone_roots`. |
| `clone_roots` | folders holding the clones those worktrees belong to. Nothing in them is deleted, except that a removed worktree's own entry under its clone's `.git/worktrees` goes with it. |
| `scratch_roots` | folders of your own for temporary builds, never a shared temporary directory such as `/tmp` or `$TMPDIR` |
| `worktree_min_age_hours`, `scratch_min_age_hours` | how long nothing may have changed (default 24 and 48, at least 1) |
| `[[exact_targets]]` | single folders you have checked yourself, pinned by device and inode (`stat -f '%d %i' PATH` on macOS, `stat -c '%d %i' PATH` on Linux) |

Paths are absolute, without `~`. A path with `..`, a symlink on the way to a root, `/`, and roots that overlap are refused, and so is a work root, scratch root or exact target that is the home directory or a folder above it. Then nothing runs.

```sh
slimemold cleanup run
slimemold cleanup run --apply
slimemold cleanup report --days 14
```

A run by hand reads GitHub with `GH_TOKEN_<OWNER>` or `GH_TOKEN` from the environment, like the [GitHub poll](#github-poll). Without one, every worktree that gets that far is kept as `github_unavailable`.

`run` only lists, also with `mode = "apply"`. Deleting takes both `mode = "apply"` and either `--apply` or the clock's daily start; `--apply` is refused under `mode = "dry_run"`, and `--dry-run` always wins. Both commands take `--json`. Only one run works at a time; a second one prints `busy` and exits 0. A run stops deleting after four hours.

The clock starts the daily run after the first applied service poll (`slimemold poll --as-clock --apply`) at or after `at`, in a process of its own, because the poll is the clock job that holds the GitHub token. So the daily run needs the [GitHub poll](#github-poll) job. A day is started once and not repeated if it fails. A day missed before midnight is made up right after it, but only if the day before had its run. The [service pause](#service-pause) stops a scheduled run before its next deletion. A run with errors, also one that cannot read its config, exits 1 and counts as a failed run for the [alerts](#alerts).

### What is deleted

**A worktree** under `work_roots`, when all of this holds:

- It is a linked worktree of a clone under `clone_roots`, listed by `git worktree list`, not locked, owned by you, on one filesystem, without submodules or another repository inside.
- It has no staged, modified or untracked file, no merge, rebase or similar in progress, and no commit made in it that is on no branch or tag, nor in the reflog of a branch, which stays. A worktree without a reflog is kept, and so is one in a clone whose config sets a content filter (`custom_filter`), because a filter can hide a change.
- Every ignored file is known build output: a Cargo `target/`, a Swift `.build/`, `.venv/`, `node_modules/`, `__pycache__/`, `.pytest_cache/`, `.mypy_cache/`, `.ruff_cache/`, or coverage data in `.coverage` and `.coverage.*`. The name is not enough: the folder needs the marker its tool leaves, and at its top only what that tool puts there. `__pycache__/` has no marker and may hold only compiled files. A coverage file must be a database with exactly the tables of coverage.py. What lies deeper in it is not looked at. Any other ignored file or folder, such as `.env`, notes, `.next/` or `.tox/`, keeps the worktree.
- Its branch has a merged or closed pull request on GitHub from the same repository and branch with exactly this head commit, no open pull request, and the commit is on GitHub. A branch whose commits are merely all in the default branch is not finished: a new branch looks the same. A worktree without a branch needs a commit in the default branch that a merged pull request put there and no open pull request points at.
- Nothing in it changed for `worktree_min_age_hours`, judged by its two top levels and Git's own records of it.

Its branch stays. Only this worktree's registration is removed; `git worktree prune` is never run, so other stale registrations stay too. To keep a worktree whatever its pull request says, run `git worktree lock PATH`.

**Under `scratch_roots`**, Cargo target folders and pytest's `pytest-<number>` and `garbage-*` folders in `pytest-of-*`, when nothing anywhere in them changed for `scratch_min_age_hours` and they have been there that long. A folder around them, up to the root, must not have been moved, added to or removed from in that time either; for the `pytest-of-*` folder, which every test run changes, only a move counts, and only until the next test run. The folder around them stays, and while a session works in it or an open task has its name, so does the build output.

**An exact target** whose device and inode still match and whose content is what `kind` says, whatever its age. `cargo_target` needs `CACHEDIR.TAG` and only Cargo's own names at its top. `quarantine` needs an inventory `.source.jsonl`: the first line is a JSON object with the `source` path, each further line one JSON string naming a top-level entry, and the entries must match it exactly. One that is already gone is listed under `absent_targets`.

Nothing is deleted while it is in use: an open file or working directory (from `lsof`), a live session ([hooklinesinker](https://github.com/nielsmadan/hooklinesinker)), a live launch record, a dispatched task that is still open, or a link on `PATH`. If one of these cannot be read, the run deletes nothing (`in_use_unknown`). A virtual machine that shares a folder can hold files in it open for a long time; the listing names the program.

Before each deletion all checks run again. The folder is then renamed into a new `.slimemold-cleanup-*` folder beside it, checked once more there together with Git's records of it, and put back if anything differs, such as a new lock or commit, or if deleting it cannot be prepared. The worktree's registration is held and checked the same way before it goes; if it changed or is in use by then, it stays and the run reports an error. Just before the first file is deleted, the run notes that beside the folder. If it fails or is cut off after that, the next one finishes the removal once nothing in the folder is open (`interrupted_removal`), unless something was added to it since. Git drops the registration of a worktree removed that way in its own clean-up later. If it is cut off before, the tree is complete, and you can move it back: later runs list the folder as `interrupted_cleanup` and leave it. They do the same with any such folder whose record of the removal is missing or damaged, and, beside an exact target, with one that does not name that target.

### Records

Each run, dry or not, is noted in the [run history](#run-history) as `cleanup-run` and writes one private file to `cleanup/runs/` in the clock's state directory, kept for 90 days. `run --json` prints the same document with `event` and `status` added; a run that did not take place prints only those two.

| Field | Content |
|---|---|
| `schema_version`, `mode`, `started_at`, `finished_at` | `1`, `apply` or `dry_run`, Unix seconds; `finished_at` is `null` for a run that was cut off |
| `disk_before`, `disk_after` | size and free space of each filesystem involved |
| `deleted` | `path`, `kind`, `allocated_bytes`, `reason`, and for a worktree `repo`, `branch`, `pr_number`, `head_sha`. In a dry run: what would be deleted. |
| `total_deleted_bytes` | their sum |
| `kept` | `path`, `kind`, `allocated_bytes`, `reason`, `idle_hours` (since the last change) and sometimes `detail`, largest first |
| `absent_targets`, `errors` | exact targets that are gone, and what went wrong |

`allocated_bytes` counts the blocks each file occupies. Files that share blocks with a copy elsewhere free less than that, so compare `disk_before` with `disk_after`.

`cleanup report` reads these files and changes nothing. It gives the latest run, what applied runs deleted in the last `--days` days (default 14, at most 90; also `by_kind`), and `growing`: kept folders that take more space than at the start of that time, going by finished runs.

Older builds ignore `cleanup.toml` and `cleanup/`, but their rules installer refuses a commit holding `rules/cleanup.toml` (`refused rules entry`) and a manifest listing it (`unknown managed files in manifest`). To keep rules installs working after a rollback, remove `rules/cleanup.toml` from the definitions repository, delete the installed link beside the sync config, and run `slimemold sync --rules-commit` so that it is `forgotten` before rolling back.

## Subscription pacing

`slimemold pace` shows how much of each subscription's week or month is used and how much room it has today. Put `pace.toml` beside the sync config, by hand or by [installing it from the definitions repository](#installing-clock-rules).

```toml
command = ["rl", "usage", "limits", "--json"]
zone = "Europe/Berlin"
day_start = "05:00"
max_age_minutes = 60
alert_after_minutes = 60

[subscriptions.blue]
provider = "codex"
account = "account-3"
weekly = "codex:*"
short = "codex:*"
slow = 0
stop = -14

[subscriptions.green]
provider = "antigravity"
account = "account-4"
weekly = "gemini-weekly"
short = "gemini-5h"
short_limit = 90
surplus = 34
surplus_end = 24

[subscriptions.gold]
provider = "opencode-go"
account = "account-5"
weekly = "weekly"
monthly = "monthly"
short = "rolling"
```

Name each subscription as its provider in `strengths.toml`. From the matching result of `rl usage limits --json`, take `provider`, the ID in `account.id` and the window keys in `data.windows`. Here the provider in Ringleader is `codex` and the subscription is `blue`, and `gold` tracks an OpenCode Go account with both a weekly and a monthly allowance. `provider`, `account` and at least one of `weekly` or `monthly` are required; a subscription may name `monthly` beside `weekly` or instead of it. The short window is optional. The example shows the defaults for `command`, `day_start`, `max_age_minutes`, `slow`, `stop` and `short_limit`. The default zone is `UTC`. Use an IANA zone name and a local `HH:MM` for the start of the day.

Use a window's exact key or end a prefix with `*`. The same prefix can match more than one window when the service can swap their slots. `weekly` takes the one match with `duration_minutes` 10080. `monthly` takes the one match with `duration_minutes` `null` or from 28 to 31 days. `short` takes the one shorter than a day, or a window with no duration when named by its exact key.

Each applied service tick runs the command once, with five seconds and 1 MiB of output allowed. The default reads Ringleader's saved figures. The clock saves the readings and pins privately in `pace.json` under `pace.lock` in the clock state directory. A failed command, a broken document or a missing figure leaves the last reading in place. The clock reports a damaged state file and starts it afresh, losing any pins in it.

- **Room.** For a weekly window, count days from the start of the week, seven days before `resets_at`. For a monthly window, count days from one calendar month before `resets_at` in UTC (clamping a reset on the 29th, 30th or 31st to the last day of a shorter month, so a month spans 28 to 31 days). Each day starts at `day_start` in `zone`. On day 1 through the last day, the share is the day number times 100 divided by the number of days in the window. Subtract the window's percentage used to get room in points. At or below `stop` the level is `stop`, then at or below `slow` it is `slow`, otherwise `ok`. `slow` and `stop` apply to both windows. When both `weekly` and `monthly` are set, the tighter window decides `used`, `room` and `resets_at` (a window at 100% takes precedence, and the later reset wins if both are full), and the stricter level counts.
- **Age.** Use `fetched_at` even if Ringleader's refresh failed. For one reset time the clock uses the highest percentage seen within `max_age_minutes`, so a redraw with a lower figure takes effect once the higher one ages out. Percentages above 100 count as 100. A change of reset time starts a new count, independently for weekly and monthly windows.
- **Unknown.** With no usable figure for a window, or one older than the limit, room is unknown and the last level stays on display. When both `weekly` and `monthly` are set and one is unknown, a known window at `slow`, `stop` or 100% still counts; if the known window is `ok`, the subscription is unknown so an unreadable window never counts as free room. The clock sends one [alert](#alerts) to the room when the figure reaches `alert_after_minutes`, then only after a known figure in between. This delay defaults to `max_age_minutes` and must be at least that long. For a subscription with no reading yet it runs from the first missed reading. When a saved reset time passes, a new week starts at zero used and `ok` until a new figure arrives; for a month this assumed zero bridges at most `max_age_minutes` past the reset and does not clear an open unknown-figure alert. The next reset is seven days (or one calendar month) after the last. A window at zero with no reset starts at the time of the reading.
- **Short window.** A short window at or above `short_limit` percent shows as full until its reset. A missing, ambiguous or unreadable short window leaves the weekly or monthly figure usable and the short window clear.
- **Surplus.** Optional `surplus` and `surplus_end` thresholds per subscription (off by default, in percentage points like `room`) mark when a subscription has much more room left than its share. `surplus_end` defaults to `surplus` when omitted and must be at or below `surplus` (setting `surplus_end` without `surplus` is refused). A surplus requires level `ok`, a known and current reading (within `max_age_minutes`), and no full short window. It starts at `room >= surplus`, stays active while `room >= surplus_end`, and ends below `surplus_end` or when any condition stops holding. The clock saves active surplus names in `pace.json`; `slimemold pace` only reads that state and never writes it.

```sh
slimemold pace
slimemold pace --json
slimemold pace pin blue slow --until "2027-01-02 12:00"
slimemold pace unpin blue
```

A pin sets the level to `ok`, `slow` or `stop` until the given time in `zone`. It leaves the figures and their age visible. When a subscription has an active surplus, `slimemold pace` prints `surplus` beside its level while keeping `level` as `ok`. For a subscription with `monthly` configured, `slimemold pace` also names the deciding window (`weekly` or `monthly`) on its line; subscriptions without `monthly` keep the shorter line. These commands and `pace move` take `--config` for the pace file and `--state-dir` for the clock state directory. Without the file, `pace` says what to configure.

`pace --json` prints `schema_version` 1, `generated_at` in Unix seconds and `subscriptions`, one object per configured subscription in file order. The same list appears in [`work --json`](#open-work). Without the file both give `subscriptions` as `null`. Each object has `subscription`, `level`, `known`, `used`, `room`, `resets_at`, `fetched_at`, `full_until`, `pinned_until`, `window` (`"weekly"`, `"monthly"`, or `null`) and `surplus` (`true` or `false`). Times are Unix seconds. A missing value is `null`. When `known` is false, `room` is `null` and the last level alone never counts as a stop. A pin takes precedence until `pinned_until`.

Installations without a `monthly` window write `pace.json` entries and pins in the same format and source hashes as earlier builds (active surplus names are stored in an optional top-level `surplus` list that earlier builds ignore, and omitted when empty), so rolling back loses neither figures nor pins; remove `surplus` and `surplus_end` from `pace.toml` before rolling back to a build that does not know those keys. When a `monthly` window is configured, remove `monthly` (and any monthly-only subscription) from `pace.toml` and let one applied tick run on this build before rolling back, so `pace.json` drops the `monthly_figures` field while keeping pins; an older build rejects unknown fields in `pace.json` and starts afresh. Older builds that predate pacing ignore `pace.toml`, `pace.json` and `pace.lock`. Their rules installer refuses a commit holding `rules/pace.toml` or a manifest listing it. To keep rules installable, remove the file from the definitions repository and the installed link beside the sync config, then run `slimemold sync --rules-commit FULL_COMMIT_ID` on this build until it reports `pace.toml: forgotten` before rolling back.

### Notices and scheduled launches

Add `[notices]` to `pace.toml` to tell running agents on the [recipient list](#the-recipient-list)
when their subscription changes level. Name subscriptions as in `strengths.toml`, for example
`openai` for Codex. An empty table enables the default messages. This example
also leaves one agent out of pacing and holds one monitor's scheduled launches at `stop`.

```toml
[notices]
slow = "Work on normal or high priority tasks, or assist others."
stop = "Work on high priority tasks only and pass assistance to others when possible."
ok = "Resume work at any priority."
exempt = ["relay-example"]
skip_at_stop = ["monitor-example"]
```

All keys are optional. The three text settings follow the subscription, its level, the difference
from its weekly or monthly share in percentage points, and the next share increase or reset in the configured
time zone. A pinned level gives the time the pin expires. A stale or missing figure leaves notices
and scheduled launches alone unless a pin is active.

The tick checks the live Bellhop binding. Claude Code, Codex and Antigravity give their provider
through the running harness. For Pi the tick uses the same [provider history](#when-a-provider-runs-out)
as `provider out`. It logs each reason it could not verify a session or its subscription once
for that session while the reason persists. A new session at `slow` or `stop` is told on the
first tick that sees it. A session that begins at `ok` is told on its first change. Bellhop delivers
when that exact session is idle. The clock saves each transition in `pace-notices.json` in its state directory
and retries failed delivery while the level still applies.

A name in `exempt` gets no notices or launch holds. For `skip_at_stop`, the provider is the one
in the agent's rendered launch entry. A scheduled `launch` slot with a known `stop` is recorded
as `deferred` with that reason. It can still run if the hold clears within its usual window.

Run `slimemold tick` to preview notices and holds. Applied ticks record notice delivery and held
slots in `slimemold log`. A paused clock sends no notices.

**Rolling back.** A build with pacing figures but without notices rejects the `[notices]` table.
Remove the table from the installed rule before switching builds. The earlier build ignores
`pace-notices.json`.

### Moving agents at night

Add a `[move]` table to `pace.toml` to let the clock move permanent agents with a row in
[`strengths.toml`](#when-a-provider-runs-out). The table also enables automatic outages for a full
week or month. Both are off without it. These are the defaults apart from the names in `stay`.

```toml
[move]
at = "03:50"
latest = "05:00"
leave = 0
back = 5
stay = ["alder", "birch"]
```

Set `at` before the first daily restart. The first applied tick from `at` up to but excluding
`latest` decides the places before it runs the schedule. Both times are in `zone`. A window can
cross midnight. If the clock misses the window, it skips that night. It uses the last saved figures
and looks again on each tick in the window while any are unknown. Once all are known, the decision
stands for the night.

The clock adds the coming day's share to each subscription's room, with each window's share capped at
100 (and takes the tighter window when both weekly and monthly are configured). On the last day the
figure is 100 minus the percentage used. A pin and the short window leave this figure alone.

- At `leave` points or less, an agent can go elsewhere. It comes home at `back` points or more.
  Set `back` above both zero and `leave`.
- An agent away from home keeps its place while it has room there. If either figure is unknown,
  it stays where it is. Only a subscription with positive room can take a new agent. If none can,
  the agent stays.
- The clock counts those already away and gives each agent that needs a place to the provider
  furthest below its share of them. With 20 points of room on one provider and 10 on another,
  the first gets two out of three. Agents keep their places when the proportions change.
- `stay` defaults to an empty list. A named agent stays home or comes home at the next nightly
  decision when its provider is open, even with unknown figures.

The nightly move changes the Bellhop entries for the next start. It interrupts nobody. A nightly
place that is open holds even when the agent's own provider goes out. A provider that is out gets no
new places. Its agents are shared out for the outage and return to their recorded places when it ends.

With `[notices]` too, a scheduled launch uses the new entry for its hold. Notices follow the running
session. An agent still running at home gets the level of its own subscription until it starts again.

`slimemold pace move` previews the move with the figures of now, even outside the window. It reads
the entries of the last sync and writes nothing. With `--json` it gives `enabled` and, when on, the
same fields as a `pace-move` entry in `slimemold log`. The log has the first look, each change and
the decision once all figures are known. Each entry gives the `night` by its starting date,
`decided`, `room_after_next_day` in points or `null` by subscription, the providers `out` and
`changes` by agent with `from` and `to`.

`provider status` and the daily digest name the agents away and the room that sent them there.
`provider status --json` and `work --json` show `nightly` while agents are away or the render is
unfinished. In `work` it is under `providers`. It gives the last `night`, `decided`, `unfinished`
and `places` by agent. Each place has `home`, `provider`, the date `since` it left home, the
`room_after_next_day` then and the return threshold `back`.

**A full week or month.** At 100% used, the service tick takes the provider out until that window's reset, even by
day. It records `slimemold-clock` as the caller and uses the ordinary `provider out` notices without
`--force`. It asks one group per tick and checks for exits on later ticks while the schedule runs.
An outage already in effect keeps its time and caller. `provider back NAME --yes` ends an automatic
outage early. The clock waits for a change in the percentage or reset before taking it out
again. A fresh reading of the same figure leaves the hold in place.

The private `pace-move.json` beside the sync config keeps the decision and the record of automatic
outages under `provider-out.lock`. The clock saves the decision first. If it stops before writing
the entries, the next applied tick or `sync` finishes the render. A plain `sync` keeps the nightly
places. If `pace.toml` is unreadable, `sync` says it kept them and `provider back` says it could
not record the hold.

To turn this off, remove `[move]` and run `slimemold sync` to restore the usual places. Do this before
rolling back. An older build ignores `pace-move.json` and uses the same `provider-out.json` for
outages. A build that knows `pace.toml` but predates `[move]` refuses the table. Without a sync the
last Bellhop entries stand until the next render.

## Model benchmarks

`slimemold models` shows the intelligence index score and benchmark cost per task for every worker profile in `spores/profiles.toml`, joined with its assignments in `spores/levels.toml`:

```sh
slimemold models           # aligned table
slimemold models --json    # schema_version 1 JSON for readers
slimemold models refresh   # fetch updated values from Artificial Analysis
```

`slimemold models` accepts `--config FILE` (default: `$XDG_CONFIG_HOME/slimemold/config.toml`) and `--state-dir DIR` (default: `$XDG_STATE_HOME/slimemold/clock`); `slimemold models refresh` accepts `--state-dir DIR` and `--scheduled`. `slimemold models` reads only the local config and `<state-dir>/models.json`; it never opens the network or reads an API key.

`slimemold models refresh` reads `ARTIFICIAL_ANALYSIS_KEY` from the environment and pulls all pages from `https://artificialanalysis.ai/api/v2/language/models/free` with the key in the `x-api-key` header (one pull per run, no retry loop; HTTP 429 stops immediately). Without `ARTIFICIAL_ANALYSIS_KEY`, `models refresh` exits `0` without writing anything; before any `<state-dir>/models.json` exists, `slimemold models` reports status `"off"` (if a key was used earlier and later removed, `slimemold models` continues to report `"ok"` or `"unread"` from the stored file). Once a fetch with a key is tried, status is `"unread"` until a complete pull succeeds, then `"ok"`. Only a complete pull replaces stored values; if a later fetch breaks off, status stays `"ok"` with the previous snapshot and `problem` holds one sentence.

Profiles are listed in `profiles.toml` order, with one row per level assignment (or one row with `level` and `provider` set to `null` when unassigned). Model names are stripped of their subscription prefix and matched exactly after spelling normalization; ambiguous or unmatched models report `null` (`no value` in text output). `beaten_by` names the highest-scoring model by the same creator in the source data (not the subscription name, since a subscription can serve models from several makers) that scores strictly higher at a strictly lower benchmark cost per task, or `null` when the profile is on no level, no such model exists, or a value to compare is missing.

Attribution: benchmark data comes from [Artificial Analysis](https://artificialanalysis.ai) (internal use only with attribution). Costs are API prices of a benchmark task, not subscription costs.

The [clock service](clock-service.md#model-scores) refreshes the scores once a day when `clock-service.toml` lets it have the key:

```toml
[jobs.models]
optional_secrets = ["ARTIFICIAL_ANALYSIS_KEY"]
```

It calls `slimemold models refresh --scheduled`, which exits `0` when a failed fetch was recorded as `problem` and prints nothing without a key; without the flag a failed fetch exits `1`. A refresh stops once its 90-second deadline passes (including between response chunks and after the last page), and the job's `timeout_secs` remains the hard limit.

## Daily digest

The clock can send one summary a day. It is off until `digest.toml` exists beside the sync config, written by hand or [installed from the definitions repository](#installing-clock-rules):

```toml
room = "digest"
at = "08:00"

[next]
sample = "~/team/notes/sample.md"
```

`room` is the destination and `at` the local time from which the day's digest may go out. `next` is optional, and its paths are absolute or under `~/`. Old `backlog` and `watch` keys are ignored and reported once per digest built. The digest uses the [same sender as alerts](#alerts), with the key `slimemold-digest-<date>` (and `slimemold-digest-<date>-report` when split into two messages).

At the first `nudge` the clock service runs at or after `at` each day, it sends one message in plain sentences. A clock that was down at `at` sends at its first run afterwards. The message has up to eleven parts:

- **What waits for you.** While `poll.toml` exists, the message opens with [what waits for the maintainer](#what-waits-for-the-maintainer), one line per item, oldest first: its age, its key, its title and its link, as in `- 3 days: owner/project#12 Add the list https://github.com/owner/project/pull/12`. Pull requests a bot opened get no line of their own: they are summed up in one line at the end of the part, `2 updates by dependabot`, with their links when they fit the line; updates by several bots share the line, as in `3 updates: 2 by dependabot, 1 by renovate`. When the list is cut, that line stays, because it stands for several items. A link over 150 characters is left out. A list that is empty and whole is the one line `Nothing is waiting for you.`; a list that may be incomplete says why, one line per problem. Snoozed items are left out of those lines and named in one line (`2 snoozed: owner/project#12, P-12`), also when nothing else waits. A digest that was already saved is sent as it is.
- **Which tasks were closed.** The part counts closed tasks only and says so; merged changes are a part of their own. Read from task lists via `[tasks]` or `digest-tasks.toml`.
- **Tasks started because of a surplus.** Optional; enabled by setting `surplus_command` in `[tasks]` or `digest-tasks.toml`. Names newly listed tasks newest first under `Tasks started because of a surplus:` and is omitted when empty.
- **The plan.** Open items from the same task lists, sorted by the configured order field.
- **What comes next.** For each agent named in `next`, the text under `## Next` in that agent's notes file, up to 400 characters. An agent with no such section is listed as having written nothing yet, and one whose file cannot be read is listed as such.
- **Dependency updates waiting.** One line per repository from the poll's list of [dependency updates](#dependency-updates), while `updates.toml` exists: the first two updates with their number and why they wait, a count of the rest, and a note when the repository could not be read, has more open pull requests than were read, or was last read more than 26 hours ago. A line stays within 80 characters by naming fewer updates, down to the bare count, never by dropping the count or a note; so at least two repositories are named, and further ones are counted. A pull request already named under what waits for you is not repeated here. The part is left out when nothing is left to name, and repeats each day until the updates are merged or closed.
- **Open without progress.** [Stale and parked pull requests](#in-the-digest) and [overdue stalled tasks](#stalled-tasks-in-the-digest), when their respective rules are enabled.
- **Merged without review by the maintainer after an independent review.** With [reviewed merge summaries](#reviewed-merge-summaries) enabled, the heading uses the configured maintainer label. A line such as `project: #129, #131` lists the merges whose opening summary says the maintainer was not needed, unless its **Look closer** line says `No`. A separate line such as `project: no readable summary on #140` accounts for a missing or malformed summary. Only numbers printed in a delivered digest count as reported. The section has a 450-character share, including its heading and overflow count, and may also use space the other parts leave free in its message up to the 3,500-character limit, wrapping a repository onto further lines when needed. Numbers that do not fit wait for the next digest, as do the numbers in an undeliverable digest. An empty section is omitted.
- **Direct-message wake problems.** Failed or unknown [recovery wakes](#unreached-direct-messages) not yet reported by a delivered digest, within the clock history retention period. The summary names the agent and the first Callboard message ID of up to two wakes, then counts any more. Full batches remain in the clock log.
- **Idle side sessions and forks.** Side sessions and forks [ended after staying idle](#ending-idle-side-sessions-and-forks), stuck after three tries, or left alone as unclear since the last delivered digest, naming the session, its session ID and how to open the conversation again.
- **Last Claude turns that were rate-limited.** An optional notice for named agents, shown only when the session reporter and live binding agree.

To read these task parts from task lists, add a `[tasks]` table to `digest.toml`, after the top-level keys, since a key written under a table header belongs to that table. `finished_command`, `plan_command`, `owner_field` and `order_field` are required; `surplus_command` is optional and off by default. A wrong or missing key refuses the whole file, so no digest goes out, a saved one included, until it is fixed; `sync` refuses such a file before installing it. An older build refuses the table (and a build predating `surplus_command` refuses that key) ([rolling back](#rolling-back-past-an-installed-digesttoml)).

```toml
[tasks]
finished_command = ["/usr/local/bin/team-list", "completed"]
plan_command = ["/usr/local/bin/team-list", "planned"]
surplus_command = ["/usr/local/bin/team-list", "surplus"]
owner_field = "assignee"
order_field = "rank"
```

The same keys, without the `[tasks]` header, can instead stay in a `digest-tasks.toml` beside `digest.toml`. That file is written by hand and is read only while `digest.toml` has no `[tasks]` table. When both exist the table is used, the file is not opened, and each digest that is built logs a `digest` event with status `old-task-file-ignored`.

The clock runs these commands as its account, so treat them as code: hand-written ones are trusted configuration on this machine, and installed ones come from the reviewed commit named to `sync`. Use read-only list commands. Each command selects its own tasks. It writes one JSON object with `schema_version` equal to the integer `1` and a `tasks` array. Each task supplies a stable string `uid`, a string `key`, a string `title`, a `fields` object, and an optional `updated` timestamp. The digest ignores state and other extra members. It runs commands only when building a due digest. Each argv runs directly with closed stdin, only `PATH`, `HOME` and `LANG` from the clock, and a five-second budget. Together the commands can add ten seconds of waiting to a nudge (fifteen with `surplus_command`). Each list must fit in 1 MiB of stdout and 5,000 task rows. If any command fails, times out, returns invalid output or exceeds either limit, the message says “The task lists could not be read, so what was finished and the plan are missing.” An unreadable task sidecar or a staged batch that would exceed its 64 MiB limit gives the same message. The digest keeps the finished-task memory and sends the other parts.

Once task memory is initialized, the clock keeps a separate date in `digest-tasks-day` before sending. A saved digest can retry its key, but removing and re-enabling `digest.toml` cannot give that key to a new message on the same day. The reservation only moves forward. It covers both the date on the saved key and the delivery day, even if the local date changes between drafting and sending. If the date file is damaged, saved messages can still go out. Restore the last reserved date (a `YYYY-MM-DD` line) before a new digest is built.

If `digest-tasks.json` disappears or becomes unreadable after a task batch was saved, the clock still sends the saved text and reports `task-memory-unreadable`. The date file tells later runs that task memory was initialized. Until it is restored, the digest gives the unreadable-lists sentence and still delivers its other sections. Restore `digest-tasks.json` from backup, keeping `digest-tasks-day` in place. If no backup exists, an operator can restore an empty reported list with `{"seen":[],"batch":null,"staged":[]}` in `digest-tasks.json`. Tasks absent from the restored history can appear again, including ones the lost history had acknowledged.

A finished line looks like `- P-35 Fix the timer (ann)`. The first digest to read both commands successfully takes every finished UID as known. Later digests list new finished tasks most recently changed first (by optional `updated` timestamp when present, otherwise reverse command order), showing as many as fit and counting the rest (`and N more`). Counted entries count as reported once the digest is delivered and do not come back the next day. A plan line looks like `P-12 Document retries (lee)`. The plan sorts by the configured numeric field ascending, with missing or nonnumeric values last, then by the number at the end of the key. Both parts keep their usual space and overflow counts.

Keys must match `[A-Z][A-Z0-9]{0,15}-[0-9]{1,10}`. Titles drop backticks and nonprintable characters, collapse whitespace to single spaces and are cut to 140 characters including the ellipsis. An owner appears in parentheses only if it matches `[a-z][a-z0-9_-]{0,23}`. An empty cleaned title leaves just the key. An unsafe key is omitted, and a task with neither a usable key nor a title appears as “Unnamed task”.

A section runs from its `##` heading to the next `#` or `##` heading; headings inside fenced code blocks do not count, and a fence ends only at a marker of the kind that opened it, at least as long.

Each part has its own share of the message, headings and counts included, so a long one cannot push out another, and each message stays under 3,500 characters. When [what waits for the maintainer](#what-waits-for-the-maintainer) fits together with the rest of the digest without shrinking the report below 60% of its shares, they go out in one message (`slimemold-digest-<date>`). When the waiting list is too long for both to fit, the clock sends two messages: the waiting list first (`slimemold-digest-<date>`) and the report second (`slimemold-digest-<date>-report`), each up to 3,500 characters, so neither crushes the other. Items of the waiting list that still do not fit are counted. The base shares of a day with every other part add up to 3,194; after any rate-limit lines are placed, the merges section may expand into the remaining free space in its message up to the 3,500-character limit. The rate-limit lines described below have no share: they go at the end of the report message when space is left after the base shares, so they are the first to be dropped on a full day. A line is cut at 200 characters. Finished entries, open items and agents that do not fit are counted in the message and are not carried over to the next digest.

To include last-turn rate limits, set `rate_limit_sessions = ["sample"]` (up to 50 distinct names) in `digest.toml` before any table headings. For each named configured Bellhop Claude agent whose current live binding and reporter agree, the digest says “Last Claude turn was rate-limited” when that marker is present. The observation can be unavailable, and does not establish an active quota, reset time or recovery. A saved retry keeps its original text. The notice uses up to 250 characters of space left after the other sections and counts omitted names when space permits. The clock must find `hooklinesinker` on its service PATH. Observation failures are reported on stderr.

The observer uses Hooklinesinker status records, not transcript contents. Bellhop’s agent inventory can also read `session_index.jsonl` in Codex homes for untitled sessions, even when only Claude agents are named. Leave `rate_limit_sessions` unset unless those reads are permitted.

Before rolling back to a build without this option, remove `rate_limit_sessions` from `digest.toml` and keep `digest.json`; a saved digest retains its text.

Before a digest is sent, its key, room, text and the state it accounts for are saved. A saved digest is sent as it is, without rerunning list commands or reading notes again. Before rolling back to an older build, let a digest saved as two messages go out first, or the older build drops the report. A digest that cannot be sent is reported as a `digest` error event on stderr and the saved one is sent again, unchanged, at the next run. The day on which a digest finally goes through counts as that day's digest, so one delivered late the next morning is not followed by a second at `at`. When the sender reports that a digest can never be delivered, the day is given up and the event names the key. It never changes the exit status of the `nudge`. No digest goes out from a run in which the installed service policy could not be read. Removing `digest.toml` removes `digest.json`.

`digest-tasks.json` keeps SHA-256 digests of finished UIDs in the clock state directory. After the first baseline, every new finished UID accounted for by a delivered digest (named or counted) enters its reported list. When `surplus_command` is configured, reported surplus UIDs are stored in optional `surplus_seen` and `surplus_staged` fields in the same file (omitted when empty and ignored by earlier builds), bounded to 5,000 entries by dropping the oldest UIDs no longer listed by `surplus_command` first once above the cap. Remove `surplus_command` from `digest.toml` or `digest-tasks.toml` before rolling back to a build that predates it. A retry uses the saved message and sender key. As with other digest sections, a final uncertain sender receipt counts as reported because the message may have arrived.

### Moving the digest into the definitions repository

1. Deploy a build that accepts `rules/digest.toml`.
2. Commit as `rules/digest.toml` the `digest.toml` in use, followed by a `[tasks]` header and the lines of `digest-tasks.toml`.
3. Run `slimemold sync --rules-commit FULL_COMMIT_ID`. The new bytes differ from the hand-written file, so it refuses with `digest.toml: unmanaged file differs`. Compare the two files, and check that the refusal names no other file.
4. Run it again with `--overwrite-rules`. That flag applies to every file in the set.
5. Once a digest has gone out, delete `digest-tasks.toml`.

The finished-task memory and the day's reservation stay where they are, so the first digest after the move neither repeats nor drops a finished task. To undo the move by committing a `digest.toml` without `[tasks]`, restore `digest-tasks.toml` first.

#### Rolling back past an installed `digest.toml`

This applies to every rollback to a build that does not accept `rules/digest.toml`, including one that a note elsewhere in this file says needs nothing removed. If `digest.toml` is hand-written and has a `[tasks]` table, such a build refuses that too: before deploying it, copy the four keys into `digest-tasks.toml`, remove the table, and keep `digest.json`. The rest of this section is for an installed file.

Such a build follows the link and reads the file, but refuses a `[tasks]` table: it sends no digest, a saved one included, and reports a `digest` error event at each run. Its state is left alone. From `513e6b8` on, such a build’s rules install also refuses any commit holding the file (`refused rules entry 'digest.toml'`) and any manifest listing it (`unknown managed files in manifest`), both without changing anything.

So turn the file back into a hand-written one **before** rolling back, on the build that installed it. When [`recipients.toml`](#rolling-back-past-an-installed-recipientstoml) is installed too, use the one pass described there.

1. [Pause the clock](#service-pause), or where the clock policy names no pause marker, stop the service that runs `nudge`. Let a running nudge finish and run none by hand until step 7. A nudge that finds no `digest.toml` deletes the saved digest state, `digest.json`.
2. In the definitions repository, commit the removal of `rules/digest.toml` and change nothing else under `rules/`.
3. Beside the sync config, copy the four keys under `[tasks]` into `digest-tasks.toml`. Keep a regular copy of the whole file and remove the link: `cp digest.toml digest.toml.hand && rm digest.toml`.
4. Run `slimemold sync --rules-commit FULL_COMMIT_ID` with the commit from step 2. It must report `digest.toml: forgotten (removed by hand, absent from commit)`.
5. Remove the `[tasks]` table from `digest.toml.hand`, then `mv digest.toml.hand digest.toml`.
6. If the older build does not know `rate_limit_sessions`, remove that key too. If it also does not accept `rules/tasks.toml` or `rules/work.toml`, now run [the tasks steps](#rolling-back-past-an-installed-taskstoml) and [the work steps](#rolling-back-past-an-installed-worktoml) on this build, leaving their deploy to step 7.
7. Deploy the older build and resume the clock. Keep `digest.json`, `digest-tasks.json` and `digest-tasks-day` where they are.

If the older build is already running, do the edits of steps 3 and 5 on a copy and `mv -f` it over `digest.toml`. That build still cannot install rules, because the manifest lists the file; roll forward to install them again, passing `--overwrite-rules` because the file no longer matches.

## GitHub poll

`slimemold poll` reads the state of the fleet's repositories on GitHub and prints what it calls for and who would be told. With `--apply` it remembers what it found and tells them; the clock runs `slimemold poll --as-clock --apply` after the tick and the nudge. It is off until `poll.toml` exists beside the sync config (write it by hand or [install it from the definitions repository](#installing-clock-rules)):

```toml
dev = "fleet-dev"
review = "fleet-review"
maintainer = "owner"
alerts_room = "alerts"

[reviewers]
alder = ["birch", "cedar"]
birch = ["alder", "cedar"]
cedar = ["alder", "birch"]
project-lead = ["alder", "birch"]

[repo."owner/slimemold"]
owners = ["alder", "birch", "cedar"]

[repo."owner/project"]
lead = "project-lead"
merged = ["deployer"]

[repo."owner/guarded"]
lead = "guarded-lead"
review = "maintainer"
```

`dev` and `review` are the GitHub accounts the agents write and review as, `maintainer` the person whose review protected changes wait for, and `alerts_room` the [alert sender's destination](#alerts) for that person. `[reviewers]` lists, per agent, the agents that may review its pull requests. `review` at the top and `[reviewers]` are needed only while some repository is `steward`, which is also what a repository without a `review` line is; with every repository set to `author` or `maintainer` both can be left out, and then only `maintainer`'s reviews are read. Each repository has either a `lead`, the one agent its pull requests belong to, or `owners`, the agents that share it. `review` is `steward` (the default: an agent from `[reviewers]` reviews), `maintainer` (only that person reviews) or `author` (the author reviews its own change and no agent is asked; that person is still told when requested on a pull request, as soon as its checks pass, and the author still hears of a review that asks for changes; for that person it behaves as `requested = "alone"` does, so a `requested` line has to be removed from such a repository). `requested` says what happens to a pull request in a `steward` repository on which `maintainer` is a requested reviewer: `after` (the default) has an agent review first and then tells that person, and `alone` asks no agent and tells that person once checks pass, for a repository where some paths are that person's alone. `merged` names agents that are told about every merge, besides the pull request's own agent (the lead, or whoever claimed it). Two repositories may not share a name under different owners, since the room's keys use the name alone. `ignored_status` names [one commit status to leave out](#leaving-one-commit-status-out) of that repository's checks, `ignored_workflows` lists [default-branch workflows to leave out](#scheduled-manual-and-dynamic-workflows) of workflow-run checks, and the optional top-level `commit_emails` lists [expected Git commit e-mail addresses](#commit-identity-check) for pull requests opened by `dev`.

Pull request findings cover changes opened by `dev` and, when enabled, [dependency updates](#dependency-updates). One line of JSON is printed per finding, with its `kind`, the repository and number, the agents it would go `to`, the `alert` key when it would go to the room instead, and a `trigger` ID. `stale` has one line per agent, [described below](#asking-the-agent):

| `kind` | When | Once per | To |
|---|---|---|---|
| `review` | in a repository where `review` is `steward`: open, not a draft, checks not failed, no approval or request for changes from `review` on the head commit | head commit | one allowed reviewer, in rotation; the same one for later commits |
| `changes` | `review` or `maintainer` asked for changes on the head commit | review | the pull request's agent |
| `maintainer` | `maintainer` is a requested reviewer, has reviewed or commented before, or reviews everything in this repository; checks passed or absent; GitHub does not report it `CONFLICTING`, nor `UNKNOWN` while the last conflict is still remembered; where an agent reviews first, its approval is on the head commit; and that person's last review is not on the head commit, unless a review is requested | head commit, and each time a review is requested again | the room, key `<name>-pr-<number>-review`, later rounds with `-<round>` |
| `red` | the head commit's checks failed | head commit | the pull request's agent |
| `conflict` | GitHub reports a conflict with the base branch | each time one begins | the pull request's agent |
| `commit-identity` | `commit_emails` is set and an open pull request opened by `dev` contains a commit (among the last 100 read) whose author or committer is not in `commit_emails`, not `maintainer`, not a dependency bot and not made via GitHub web | foreign commit | the pull request's agent |
| `red-main` | the default branch's head commit has failed checks | commit | the lead, else the agent of the pull request that produced it, else one of the owners: which one follows from the commit and the owners' names, so it stays the same from run to run, does not depend on the order they are listed in, and varies from commit to commit. Once an owner has been told, or has a notice waiting to be delivered, no other owner is, unless that owner is taken out of the config |
| `workflow-red` | a `schedule`, `workflow_dispatch` or `dynamic` workflow's newest finished decisive run on the default branch failed (`failure`, `timed_out` or `startup_failure`) within the last 40 days | failing streak and workflow | the lead or one owner, chosen as for `red-main`, all newly failing workflows for that recipient in one message |
| `red-reminder` | a default branch, dependency update or workflow has stayed red for `remind_days` without a new notice; only with [`red-reminders.toml`](#red-reminders) | `remind_days` from the last notice (or first sighting if never told) | the present lead or owner, all due items for that recipient in one reminder message |
| `update-red` | a configured bot's open, non-draft update has failed checks and `notify` is on | head commit | the lead or one owner, chosen as for `red-main` |
| `update-stuck` | a configured bot's open, non-draft update has passed checks, has auto-merge enabled and opened at least 24 hours ago, and `notify` is on | head commit | the lead or one owner, chosen as for `red-main` |
| `task-pickup` | the configured command lists a waiting task | task UID and recipient, until the UID leaves the list | the agent for its area, or the triage recipient |
| `worker-idle` | a verified worker with an open task, no claimed PR and intact launch processes has been idle for the configured interval | idle period | the agent that made the task request |
| `worker-silent` | a verified live worker (including one with a claimed PR) has stayed silent while working, or idle with a `rate_limit` or `error` problem, for `silent_minutes`, and stayed silent after one wake message (or the wake could not be delivered); or it has waited at a permission prompt for 15 minutes; or it reports running subagents and none of them has written its transcript for `silent_minutes` | silent period, prompt or stalled subagent | for silence first one Bellhop wake to the worker's session, then the agent that made the task request |
| `stale` | a pull request had no update for `quiet_days`, is not parked and does not wait for the maintainer; only with [`stale-pulls.toml`](#stale-pull-requests) | last update and agent, and again after each further `quiet_days` | the pull request's agent, all of its own in one message |
| `no-reviewer` | a review is wanted and `[reviewers]` has no entry for the pull request's agent | | nobody; printed at every run until the config names a reviewer |
| `unclaimed` | a pull request in a repository with `owners` has no known agent | | nobody; its `review`, `changes`, `red`, `conflict` and `commit-identity` findings are held unless a [retired claim](#retiring-an-unfinished-spore) supplies a recipient for PR findings |

In a repository with `owners`, the agent that opened a pull request says so, since every agent opens them as `dev`:

```sh
slimemold pr claim https://github.com/owner/slimemold/pull/12
```

The agent is found the way `slimemold exit` finds its caller: the one live Bellhop binding among the command's parent processes. So the command works only as a direct tool call in a fleet session, and no argument or variable can name another agent. The claim is kept in `claims.json` in the clock's state directory, and from then on the pull request's findings go to that agent. Claiming again is harmless. A claim is refused when another agent or another agent's dispatched attempt holds it, when the repository is not in `poll.toml`, and when `claims.json` or an existing `dispatch.sqlite3` cannot be read (an unreadable `claims.json` also stops `poll`). A claim routes findings; it approves nothing.

A dispatched worker uses [`slimemold spore claim`](#claiming-pull-requests) to record both its attempt and its dispatching lead. In a repository with a `lead` the pull requests are the lead's, and `pr claim` is [`spore claim`](#claiming-pull-requests) under another name: it records the pull request for the calling dispatched worker in the dispatch store, routes nothing, and is refused for every other caller.

GitHub withdraws a review request as soon as the person reviews or comments. So a pull request stays that person's from then on, and under `alone` it never falls back to an agent's review.

The preview reads `poll.json` without changing it and takes from it what decides who reviews: for each pull request its agent, the reviewer already selected and whether the maintainer is involved, and for a pull request it has not seen yet the turn counters, read in the order the next run will read the repositories. A selected reviewer has not necessarily been told: a first look or a waiting notice records the selection too. Everything else the preview prints as a first run would, whether or not it was sent before.

A merge tells the pull request's agent and the `merged` agents once; the preview leaves past merges out. After a long gap the merged pull requests are read back to the last one remembered, up to about a thousand or until time runs out. If that does not reach it, no merge is reported and the place is kept, so the next run reads again. Titles and other free-form text from GitHub stay out of findings. The standalone messages below can include a validated target branch.

### Workflow runs of a tag

GitHub adds the runs of a tag to the checks of the commit the tag points at. A release that fails would then make the default branch count as failed, although nothing on the branch did. The poll therefore judges a failed commit without the runs that pushing a tag started, on the default branch and on open pull requests alike. A failed run of the branch still counts, and a failed release is not reported by the poll at all: whoever releases has to watch it.

This uses the further query described below. A token that may not read check suites cannot tell the runs apart, so there a failed release still counts. So it does when a tag's workflow has more than 50 check runs, or when its runs do not match GitHub's count for the commit; the poll then prints a `status-unread` line.

### Commit identity check

To catch commits written with a stray Git identity (for example after a test changed local Git settings), list the expected commit e-mail addresses at the top level of `poll.toml`:

```toml
commit_emails = ["dev@example.com"]
```

One or more distinct e-mail addresses are accepted and compared case-insensitively. Without `commit_emails`, nothing is checked and the GitHub query stays unchanged.

When `commit_emails` is set, the poll extends the existing open-PR GraphQL query to fetch the last 100 commits for each open pull request (up to 50) in the repository (no extra query), and checks only those opened by `dev`. Commits made by GitHub itself (`committedViaWeb`, such as a web merge of the base branch, a web edit or an applied suggestion), commits authored or committed by `maintainer`, and commits by dependency bots are not faults. Commits whose e-mail is linked to an unrelated GitHub account are still reported. Commit signatures are not read or checked.

When a commit carries an unexpected author or committer identity, the pull request's agent (or live dispatched worker, falling back to the lead) is told once per foreign commit with its commit SHA, its unexpected identity, and instructions to rewrite the commit with the right identity and check the clone's Git configuration. Delivered commit SHAs are remembered in `poll-identity.json` beside `poll.json` across restarts; a new head with a new foreign commit is reported again, and removing `commit_emails` removes `poll-identity.json`. For a pull request with more than 100 commits, commits older than the last 100 are not seen and the poll logs a `commits-cut` line. `slimemold poll --config FILE` previews `commit-identity` findings (with `detail`) without sending.

**Before rolling back** to a build without `commit_emails`, remove that key from `poll.toml` (the same way as `ignored_status`): an older build refuses the whole `poll.toml` when it contains an unknown key. `poll.json` is unchanged and `poll-identity.json` is ignored by older builds, so state files need no preparation.

### Leaving one commit status out

A service connected to a repository can put a failed status on commits for reasons that say nothing about the code, such as a hosting service that declines to deploy a commit by a certain account. The default branch then counts as failed on every commit, and no pull request there reaches `maintainer`, which needs passed checks. Name that one status on the repository:

```toml
[repo."owner/site"]
lead = "site-lead"
ignored_status = { context = "acme-host", description = "Deployment was held" }
```

Both texts have to match exactly. The same context with another description is a failure like any other, and so is the same description under another context. Where the status has failed, the default branch and each open pull request are judged on what else is on the commit, in the findings, the [update notices](#dependency-updates) and the [pull request list](#pull-request-list):

| Besides the named status | The commit counts as |
|---|---|
| another status or a check run that failed, or is in a state this version does not know | failed |
| otherwise, a status or check run that has not finished, or an unfinished check suite of a `push` or `pull_request` workflow | still running |
| otherwise, at least one status or check run | passed |
| nothing at all | no checks, which `maintainer` is told about like passed ones |

A token that may read neither single check runs nor check suites is enough: the check runs are judged by GitHub's count of them per state. Where the token may read check suites, a workflow that [could not start](#github-poll) still counts as failed. Without them it is not detected, as on any repository such a token reads.

**Known limit:** a commit on which nothing but the named status has registered yet, such as a new push whose CI has not created a check run, reads as no checks or, beside other finished ones, as passed. `maintainer` can then be told about the pull request before all its checks have run. A check that fails later is still reported to the pull request's agent, unless that commit was already reported as failed.

This costs one further query for each read of the repository in which some commit is failed, and none otherwise. If that query fails or is refused, or lists fewer checks than GitHub counts (or the commit has 20 check suites or more, all that are read), the affected commits stay failed, with the findings that follow from it, and the poll prints a `status-unread` line with the repository, the number of commits and the reason. That line alone does not fail the run. If the round has no time left for the query, it is not started: the poll prints the same line with the reason `out of time`, treats the affected commits' checks as unknown, as with [withheld checks](#github-poll) except that no fault is stored and no review is asked for, and starts the next round with this repository, unless an earlier one also has to be read again. If this happens on the first look at a repository, a failure that was already there is reported once it can be judged. If the query is under way when the time runs out and then fails without an answer, the whole repository is `skipped` instead. The preview, which does not check the time before the query, then skips the repository in both cases. The hourly update read has no such limit.

**Before rolling back** to a build without `ignored_status`, remove the key: that build refuses the whole `poll.toml`, so it polls no repository, and every other command that reads the file fails too. For a hand-written file, delete the line. For an [installed one](#installing-clock-rules), commit the removal to the definitions repository and run `sync` with the current build first. `poll.json` needs no preparation. The older build sees the status again and reports the commits that carry it as failed, once each.

### Scheduled, manual and dynamic workflows

GitHub leaves `schedule`, `workflow_dispatch` and `dynamic` (such as Dependabot update) runs out of a commit's `statusCheckRollup`, so `red-main` does not see them. For every watched repository in `poll.toml`, the poll queries GitHub's REST API separately for each of those three events on the default branch (up to 100 runs per event, so busy `push` traffic cannot crowd out weekly runs). Reads are spread across rounds: at most 3 repositories per poll round (oldest checked first, at most once per hour per repository). They have up to 15 seconds of their own after the poll's other reads, and stop earlier when the rest of the poll needs the time; what was found and not sent goes out in the next round. A repository that was not reached is logged as `workflows-skipped` and comes first in the next round. The preview (`slimemold poll` without `--apply`) reads every repository instead, four at a time, for up to 60 seconds after its other reads.

Each workflow is judged by its newest finished run on the default branch among `schedule`, `workflow_dispatch` and `dynamic` events; `push` and `pull_request` runs are ignored here so a later push does not mask a failing scheduled run and commits are not reported twice. `failure`, `timed_out` and `startup_failure` count as failures; `cancelled` and `skipped` neither start nor clear a failing streak; `success` and `neutral` end the streak. Dynamic runs that append a per-run `- Update #<n>` suffix (such as Dependabot's `uv in /. - Update #12345`) are grouped by stripping only that suffix: separate ecosystems stay distinct, weekly ecosystem runs share one streak, and targeted `for <package>` runs stay in their own group so a targeted success does not clear a failing weekly run. A workflow whose newest failed run is more than 40 days old expires and is dropped.

A failed manual run is also cleared by a later successful run of the same workflow that pushing a tag started: a release workflow normally runs from a tag, and repeating it by hand only to clear the failure could publish again. A push to a branch does not count, and scheduled and dynamic failures are not cleared this way. While the newest finished manual run of a workflow is a failure less than 40 days old, even once cleared, this costs one further request for its newest 100 successful push runs, and one more for each distinct name among them, up to ten, until one is a tag. If that request fails, the poll treats the manual and scheduled runs as unread and keeps what it knew; if the token may not make it, the failure stands.

Unlike commit findings, the first look at a repository does not silently baseline existing failures: it reports what is failing now, grouped into one message per recipient with each workflow's name, the link to its newest failed run, since when the streak has failed, and a reminder that these jobs may be skipped on pull requests and should be verified by running the workflow on the branch, unless that would publish something. State is kept in `poll-workflows.json` beside `poll.json`. If a token may not read workflow runs (HTTP 401, 403 without rate-limit headers, or 404), the poll logs `workflows-withheld`, fails once for that repository, and leaves the rest of the poll unaffected. Rate-limit responses (HTTP 429, or HTTP 403 with `X-RateLimit-Remaining: 0` or `Retry-After`) are treated as unreachable and stop workflow reads for the rest of the round.

To leave specific workflows out of a repository's checks, list their normalized names or workflow file paths:

```toml
[repo."owner/project"]
lead = "project-lead"
ignored_workflows = ["Nightly", ".github/workflows/experimental.yml"]
```

**Before rolling back** to a build without `ignored_workflows`, remove that key from `poll.toml` (the same way as `ignored_status`). `poll.json` is unchanged and `poll-workflows.json` is ignored by older builds, so state files need no preparation.

### Red reminders

`red-main` and `update-red` are reported once per commit, and `workflow-red` once per failing streak; a default branch that was already red on the poll's first look is baselined and never reported. To remind the present lead or owner when any of these stays red, put `red-reminders.toml` beside `poll.toml` (write it by hand or [install it from the definitions repository](#installing-clock-rules)):

```toml
remind_days = 3
```

`remind_days` is the only key and is required: a whole number of days, at least 1. Without the file, reminders are off and no reminder state is written (any reminder already stored by Callboard is still followed to its receipt).

- **What is reminded:** failing default branches (`red-main`), failing dependency updates (`update-red`, when `updates.toml` has `notify = true`), and failing default-branch workflows (`workflow-red`). No extra GitHub reads are made; reminders use the snapshots the round already read together with `poll-updates.json` and `poll-workflows.json`.
- **When:** the period counts from the last notice about the same item — its first notice or a previous reminder — or from the first time the poll saw it red if nothing was ever sent (which also covers what was already red at baseline). A new red commit on the default branch or on a dependency update triggers its own first notice and starts the period again while keeping the original red date. A reminder is never sent in the same round as a first notice for the same item, and never twice for one period, including while a stored Callboard message is waiting for its receipt.
- **Unknown is not green:** an unreachable repository, withheld checks, unfinished checks, a truncated open pull request list, or an unreadable or withheld workflow check keeps the item and its date unchanged and sends no reminder on that round. Only a known passing result, a closed or merged update, a recovered or expired workflow, or removing the repository from `poll.toml` clears it.
- **One message per recipient:** each round sends at most one Callboard DM per recipient with all of their due items (oldest first, up to 15 per message; any rest follow with the next run). Each line names the repository, what is red, since when it is known to be red, and the link, and the message states that it is a reminder. Reminders go to the present `lead` or `owners`, chosen as for the first notice. Delivery stays within the poll's deadline reserve so later poll rounds keep their share.
- **Preview and state:** `slimemold poll` (without `--apply`) prints due reminders as `red-reminder` preview lines without changing state. State is kept in `poll-red-reminders.json` under its own lock `red-reminders.lock`; an unreadable file is left alone and fails the round with `red-reminders-error`.
- **Going back:** `poll.toml`, `poll.json`, `poll-updates.json` and `poll-workflows.json` are unchanged, and older builds ignore `red-reminders.toml`, `poll-red-reminders.json` and `red-reminders.lock`. To keep `slimemold sync --rules-commit` working on an older build, remove `rules/red-reminders.toml` from the definitions repository and delete the installed link beside the sync config, then sync once with this build so it reports the file `forgotten`.

### Reviewed merge summaries

To include independently reviewed merges in the daily digest, put a file named `reviewed-merges.toml` beside `poll.toml` and `digest.toml` (write it by hand or [install it from the definitions repository](#installing-clock-rules)):

```toml
maintainer_label = "Pat"
```

Use the name as written in the pull request summary (1–64 printable characters). The first complete poll of each repository with this file present takes its current merges as past. Subsequent polls record only pull requests opened by `dev`. The two routing answers describe the review route; the poll does not verify review history.

The ordinary merged-pull-request query and each page after a gap also request the description. Parsing reads at most its first 8 KiB. It expects an opening `## Reviewed` heading, a blank line, and a first marked line (`✅` or `⚠️`) labelled **For Pat** whose answer begins with a literal `Yes` or `No`. The block is the lines from there to the first blank line or the end of the description; which further lines it has, marked or not, is each installation's own choice, so a changed template needs no new Slime Mold version. A marked `**Look closer:**` line in the block must also begin with a literal `Yes` or `No`, and the first one counts; a `Look closer` line below the block, after a blank line, does not. For example:

```markdown
## Reviewed

✅ **For Pat:** No — routine change\
✅ **What:** what changed and why it matters\
✅ **Why:** the reason for the change\
✅ **Code review:** who reviewed it and what they found\
✅ **QA:** what was checked\
✅ **Made by:** who wrote the change
```

The digest lists unreadable summaries and merges where **For Pat** says `No`, except those whose **Look closer** line says `No` too. A Slime Mold build from before free-form blocks reads a block with other lines as unreadable. The merge list keeps no title, description or explanation from a merged pull request; only the [pull request list](#pull-request-list) keeps titles and the two answer lines. A missing description counts as unreadable. If the enhanced query fails, the poll retries that page with the next simpler query if time remains (the [pull request list](#pull-request-list)'s query, then this one, then the ordinary one; an unreachable GitHub skips straight to the ordinary one), and uses that one for the rest of the repository. Merges read without descriptions count as unreadable. If the first page cannot be retried before the deadline, the repository waits for the next run. If a later page runs out of time, the poll still delivers findings from the first page. An incomplete traversal holds both merge cursors and adds no merges to the digest. If two PRs in one repository merge in the same second and the second is first seen in a later poll, the ordinary merge notice and this list both miss that second PR.

The poll saves its ordinary memory first. In `reviewed-merges.json` it then keeps each repository's classification label, cursor and outstanding PR numbers, merge dates and unreadable flags. The digest saves the numbers it actually lists with its pending message; a successful poll drops numbers acknowledged in `digest.json`. A failure to read or save the merge list produces a `reviewed-merges-error` and fails the run after the ordinary round has completed. Merges from that failed update are skipped. A digest that cannot read the option or list reports the error and delivers its other sections. If the configured name changes, outstanding entries under the former name appear as unreadable for the new name. Ownership is determined by the configured developer account at collection time. Removing the option disables collection and the next poll removes the list.

### Pull request list

`slimemold pulls --json` prints the pull requests `dev` opened in each repository of `poll.toml`, as the poll last read them, and what each one waits for. It calls nothing on GitHub: with `--apply` the poll writes what it read to `pulls.json` in the clock's state directory, once per run, after it has sent its findings and saved `poll.json`. The command finds `poll.toml` and the state directory as `poll` does, with the same `--config`, `--state-dir` and `--as-clock`. It exits 0 with one JSON document, and 1 with one line on stderr when the poll is off or `pulls.json` is missing or unreadable.

```json
{"schema_version": 1, "generated_at": 1766400000, "maintainer": "owner", "warnings": [],
 "repos": [{"repo": "owner/project", "read_at": 1766399700, "complete": true, "history_since": 1765190400,
   "pulls": [{"number": 12, "url": "https://github.com/owner/project/pull/12", "title": "Add the list",
     "state": "open", "agent": "project-lead", "head": "<sha>", "checks": "passing", "conflict": false,
     "created_at": 1766300000, "updated_at": 1766390000, "closed_at": null, "closed_by": null,
     "closing_comment": null, "merged_at": null, "merged_by": null,
     "answers": {"maintainer": false, "look_closer": true},
     "maintainer_text": "No — routine", "look_closer_text": "Yes — the query",
     "waiting_for": {"kind": "reviewer", "who": "alder"}, "stale": false, "parked": null}]}]}
```

Times are Unix seconds, and an absent value is `null` (`stale` and `parked` alone are left out where they do not apply). Every repository in `poll.toml` has an entry. `read_at` is `null` for a repository never read. `complete` is `false` when the last read failed, ran out of time or could not get the list's fields. The pull requests shown are then those of the last good read, and `read_at` is that read's time. `complete` is also `false` when the open list was cut: more than 50 open pull requests, or reviews or review requests left unread. A cut read shows what it read.

`history_since` says from when on the closed and merged lists are whole: a Unix second no earlier than 14 days ago, or `null` when unknown (a repository never read). A read returns only the 30 most recently updated closed pull requests and the merges back to the poll's last place. It covers back to the second after the oldest of those, since others may share that second. What it covers is joined to what earlier reads kept, and a read that sees both lists whole restores the full 14 days. When a read does not reach back to the previous one, pull requests closed or merged in between may be missing, and `history_since` moves forward to the oldest point that read covered. A run that read a repository without the list's fields leaves its last list in place, and the next list has to reach back to that list's read. `read_at` is the time the read began. A repository's first list therefore starts at the oldest point its first read covered, and `history_since` moves back day by day until it reaches 14 days.

- `state` is `draft`, `open`, `closed` (closed without merging) or `merged`. Only pull requests opened by `dev` are listed. Open ones are those the poll reads (at most 50). Closed ones are listed for 14 days, at most the 30 most recently closed. Merged ones are listed for 14 days. Each read adds the 30 most recently updated closed pull requests and the merges it read to those already kept.
- `agent` is the lead, else the claim, else the agent the list had while the pull request was open. `checks` is `passing`, `failing`, `running`, `none` or `unknown` (GitHub withheld the commit's check state from the token, or the poll had no time left to [judge a failed commit](#leaving-one-commit-status-out); the poll treats it as neither passed, failed nor running), and `conflict` is `true`, `false` or `null` when GitHub has not decided. Neither is read for closed and merged pull requests, which show `none` and `null`.
- `closing_comment` is the last comment on a closed pull request, as plain text cut to 300 characters. `closed_by` is whoever closed it, as long as the closing is among the last five close and comment events, and `null` otherwise. Both are `null` for merged pull requests, which have `merged_by`. Pull requests are listed by number, highest first.
- `answers`, `maintainer_text` and `look_closer_text` come from the `## Reviewed` block that [reviewed merge summaries](#reviewed-merge-summaries) parse. They need `reviewed-merges.toml`, and they are `null` without it or when the block does not parse. A block without a **Look closer** line has `look_closer` and `look_closer_text` as `null`. The two texts are the rest of the **For** and **Look closer** lines, from `Yes` or `No` on, cut to 200 characters.
- `stale` and `parked` are on open and draft pull requests only. `stale` is `true` or `false`, and `null` when unknown: [stale pull requests](#stale-pull-requests) are not switched on, or `warnings` says what could not be read. `parked` is an object with the `reason`, the time `at` and the agent it was parked `by`, or `null` when the pull request is not parked; while `stale` is `null` it says nothing.
- `warnings` lists, as texts, what kept `stale` and `parked` from being told: a rule file or a parking file that cannot be read. The rest of the list is unaffected.
- Titles and other text are shown with control characters replaced by spaces and are never interpreted.

`waiting_for` comes from the same rules that decide the poll's findings, so the list and the findings agree. The first case that holds decides:

| `kind` | `who` | When |
|---|---|---|
| `nothing` | `null` | closed or merged |
| `maintainer` | `maintainer` | the `maintainer` finding's conditions hold, whether or not the room has been told yet |
| `checks` | the agent | checks failed (the `red` finding) |
| `conflict` | the agent | GitHub reports a conflict, or has not decided since one the poll remembers (`conflict`) |
| `author` | the agent | `review` or `maintainer` asked for changes on the head commit (`changes`) |
| `nobody` | `null` | no agent is known (`unclaimed`) |
| `reviewer` | the selected reviewer, or `null` when none is allowed | an agent's review is due (`review`, `no-reviewer`) |
| `checks` | `null` | checks are still running, or their state is unknown |
| `merge` | the agent | not a draft, GitHub reports it mergeable, and no review by the maintainer is outstanding: nothing is left but the merge |
| `author` | the agent | anything else, such as a green draft |

"The agent" in the table is whoever receives that finding: the lead, the claim or a retired claim's recipient.

The list rides on the poll's own query. That query also asks for open pull requests' titles and times, and the merged pull requests' titles, times, head and merger. It asks for the 30 most recently updated closed pull requests with their last five close and comment events, and it asks for descriptions when `reviewed-merges.toml` exists. By GitHub's rate-limit formula this costs 235 requests' worth instead of 204, still 2 points per repository, and 3,321 nodes instead of 3,141. If GitHub refuses that query, answers it with a server error such as a 504 timeout, or answers unexpectedly, the poll reads the repository with its previous query within the same deadline, and the list keeps that repository's last good read. So a query that only fails on GitHub's side for being heavier never costs the poll its findings. If GitHub cannot be reached at all, the poll makes only the attempts it made before: none more without `reviewed-merges.toml`, one ordinary query with it. A run in which some repositories were read without the list's fields prints one `listing-unread` line naming them. A list that cannot be written prints `pulls-error` and changes nothing else the run does, its exit code included.

The 14-day window is applied again when the command runs, so the closed and merged rows and `history_since` agree as of `generated_at`. `pulls.json` is a separate file written whole (a temporary file renamed into place). It records the `dev` login and the `maintainer_label` it was written with. When the label changes, kept rows lose their `answers` and the two texts until a read parses them again. If `dev` changes, the command exits 1 until the next poll rebuilds the list for the new login. This build treats a damaged file, or one written by a later schema, as absent, and the next run writes a fresh one.

### Stale pull requests

A pull request that nobody touches is easy to lose. To have the list say which ones are, their agents asked about them and the [daily digest](#daily-digest) name them, put `stale-pulls.toml` beside `poll.toml` (write it by hand or [install it from the definitions repository](#installing-clock-rules)):

```toml
quiet_days = 3
```

`quiet_days` is the only key and is required: a whole number of days, at least 1. Without the file nothing is judged, stored or forgotten, and parking is refused.

An open or draft pull request in the [list](#pull-request-list) is **quiet** once `quiet_days` full days lie between its last update on GitHub and the poll's last read of its repository. Counting to the read, not to the present, keeps an outage from making anything look stale. Whatever GitHub counts as an update restarts the time: a commit, a comment, a review, a label. A pull request is **stale** when it is quiet, is not parked and does not wait for `maintainer` (its `waiting_for` has another `kind`).

A pull request that rightly waits is parked by its agent, with the reason:

```sh
slimemold pr park https://github.com/owner/project/pull/12 --reason "waits for the upstream release"
slimemold pr unpark https://github.com/owner/project/pull/12
```

Only the pull request's agent may do either: the repository's `lead`, or whoever [claimed](#github-poll) it where there are `owners`. The caller is found as for `pr claim`, from the one live Bellhop binding among the command's parent processes, so it works only as a direct tool call in that agent's session. Everyone else is refused and told whose it is. A dispatched worker cannot park, not even a pull request it claimed: it asks that agent. A pull request nobody has claimed is claimed first. Neither command takes `--config` or `--state-dir`: both read `poll.toml` and `claims.json` where `spore claim` finds them, under `XDG_CONFIG_HOME` and `XDG_STATE_HOME` or their defaults. This keeps agents from parking each other's pull requests by mistake; it is no barrier against a program that runs as the same user, which could point those variables elsewhere or write the files itself. The list must show the pull request as open or draft to park it, so a new one can be parked after the next poll.

The reason is one line of plain text: control characters and line breaks become spaces, runs of spaces become one, and it is cut to 200 characters. Parking again with the same reason changes nothing; another reason, or a new agent, replaces the old parking. Both commands print one line of JSON. Its `status` is `parked`, `already-parked`, `unparked` or `not-parked`, `agent` is the caller, and `parked` is what is now stored, as in the list.

A parked pull request stays parked until it is unparked. There is no expiry. Unparking an old one makes it stale at once. The parking is forgotten when the poll sees the pull request closed or merged, when a complete read no longer shows it open, and when its repository leaves `poll.toml`. A pull request that is merely missing from a read that failed or was cut stays parked.

The poll reads the 50 most recently updated open pull requests of a repository. With more than 50 open, the quietest are the ones left out: they are neither shown nor called stale nor asked about, a parking they have is kept, and they cannot be parked anew. The repository's `complete` is `false` then.

Parking is kept in `parked.json` in the clock's state directory, apart from `pulls.json`, and the two are joined when `slimemold pulls` runs. A `parked.json` or a rule file that cannot be read is named in `warnings` and by `pr park`, and left alone. The poll then prints one `stale-pulls-error` line and otherwise runs as usual, its exit code included.

#### Asking the agent

Each `slimemold poll --apply` ends by sending every agent that has stale pull requests one Callboard DM with all of them, oldest first:

```text
From the clock: these pull requests have had no update for 3 days or more.
- owner/gadgets#12: 9 days, waits for its merge: https://github.com/owner/gadgets/pull/12
- owner/gadgets#15: 4 days, its checks failed: https://github.com/owner/gadgets/pull/15
For each one, do one of these: continue it, park it with a reason (slimemold pr park <url> --reason "<why it waits>"), or close it.
```

Days are whole days, rounded down. With a single pull request the command holds its URL. A message names at most 15; the rest follow with the next run. The clock closes, labels and comments on nothing.

- **How often:** a pull request is told once, then again after each further `quiet_days` without an update. An update starts both times over. A new agent is told once, also inside that time.
- **The first run tells.** Whatever is stale when the rule file arrives is in the first messages. `slimemold poll` prints them beforehand, one line for each agent, with the `text` and the `triggers`. The preview judges the list that the last `slimemold poll --apply` stored and does not look at pauses or restart windows. If that list, the rule file or the parking cannot be read, or no list is stored yet, it prints `stale-pulls-error` instead, with its exit code unaffected.
- **Who gets it:** the agent the pull request has at that moment, as for parking: the repository's `lead`, or the agent whose claim stands, if it is on the [recipient list](#the-recipient-list), which this needs. For any other the run and the preview print `recipient-removed` with the `target`, and nothing is sent. A pull request that nobody claims, or whose claims name different agents, is not told to anybody, even while the list still shows its last agent. One claimed since the last read waits for the next run.
- **Before each message** the rule file, the parking, the claims, the recipients, the clock policy, the pause and the restart window are read again. What changed in between is respected; a message that no longer applies is withdrawn. If `poll.toml` is no longer what it was when the run started, the run sends no further message; the next one lists and asks with the new settings.
- **Failures:** a message that could not be delivered is tried again on the next two runs and does not count as told. After the third failure the run fails once, naming the agent and the pull requests. That counts as told, so the next try is `quiet_days` later. A message that Callboard stored is not written again while its ring is on the way, however long that takes; the quiet time then counts from its delivery. The digest shows the pull request meanwhile.

The message is the narrower of the two. It rests only on a repository that this run read completely and on a list that this run could store. If storing it failed (`pulls-error`), nobody is asked, but a message already stored is still followed to its receipt. It also skips a pull request whose `checks` are `unknown`, since such a one might be waiting for the maintainer. The list and the digest still show both: a list may show what was last known, with the time of the read, but an agent should not be asked to act on it.

What was told is kept in `poll-stale.json` in the clock's state directory, with its own lock `stale.lock`: agent, last update, time and round for each pull request, and no titles. An entry goes when its pull request ends. A file that cannot be read, or is over 1 MiB, is left alone; nothing is sent and the run fails with `stale-nudge-error` until it is repaired or removed, also after the rule file is gone. After a removal every stale pull request is told once more.

#### In the digest

While the rule file exists, the digest has one part for stale and parked pull requests. This one is at its limit:

```text
Open without progress:
gadgets#12: 9 days, alder
widgets#3: 6 days, no agent, read 30h ago
gadgets#15: 4 days, alder
gadgets#9: 14 days, birch, parked: waits for the upstream release that fixes th…
and 3 more parked
```

Stale ones come first, then parked ones, each oldest first. A line is cut at 80 characters; the full reason is in `slimemold pulls --json`. The part has 300 characters. It takes 150 from the plan and 150 from what comes next, and only on a day it appears. What does not fit is counted. If the rule file, the list or the parking cannot be read, one sentence says so without hiding [stalled tasks](#stalled-tasks-in-the-digest). A digest that was saved and is sent again keeps its text.

#### Going back

Rolling back to `4d81f6c` or `a8bc52b` needs nothing removed, except for [`strength` in a definition](#when-a-provider-runs-out), [an installed `tasks.toml`](#rolling-back-past-an-installed-taskstoml), [`work.toml`](#rolling-back-past-an-installed-worktoml), [`digest.toml`](#rolling-back-past-an-installed-digesttoml) or [`recipients.toml`](#rolling-back-past-an-installed-recipientstoml). Both ignore `poll-stale.json` and `stale.lock`, and send a saved digest unchanged. They also ignore `stale-pulls.toml`, `parked.json` and its lock, and they read `pulls.json`, which this build writes as before. Neither can install rules while `stale-pulls.toml` is among them: it refuses a commit that holds the file (`refused rules entry`) and a manifest that lists it (`unknown managed files in manifest`), and changes nothing. To keep rules installable there, remove the file from the repository and beside the sync config and sync once with this build, which reports it `forgotten`. Removing the file later switches the feature off and leaves `parked.json` and `poll-stale.json` alone, except that a message already stored is followed until its receipt is settled.

### Dependency updates

Pull requests a bot opens are read too, once `updates.toml` exists beside `poll.toml` (write it by hand or [install it from the definitions repository](#installing-clock-rules)):

```toml
bots = ["dependabot"]
protected = [".github/workflows/"]
```

`bots` are the logins whose pull requests count; `protected` are path prefixes that belong to `maintainer` whoever opened the change, and defaults to the workflows directory. The preview then prints one more line per pull request of a bot that has passing checks and that nothing will merge on its own, with `kind` `update` and a `reason`:

| `reason` | Meaning |
|---|---|
| `maintainer path` | GitHub requests `maintainer`'s review, or the update changes a protected path |
| `major` | the versions in its title differ in their first number |
| `no auto-merge` | none of the above, and auto-merge is not enabled on it |
| `no checks` | no check ran on its head commit, so it is not counted as passing |

The line also carries `incomplete`: true when the update changed more files than were read while protected paths are configured, or has more review requests than were read. The reason then rests on what was read, and the maintainer's part cannot be ruled out.

For the digest, an update with passing checks and auto-merge enabled, one with checks still running or failed, and a draft are not listed; one with no checks at all is listed as `no checks` whether or not auto-merge is enabled. Nothing is sent for these lines, and the update's title is read only to tell a major version; it is never printed. The extra fields are asked of GitHub in a query of their own, and only while `updates.toml` exists; the ordinary poll reads the default branch name along with its commit.

With `--apply` the poll also keeps the list in `updates.json` in the clock's state directory, for the daily digest. After its own round is saved and its lock is free, each run reads the updates of at most one repository, the one read longest ago, and only when that was an hour or more ago and enough of the run's time is left for one request. So every repository is read about once an hour, and the list never delays another poll. The list has a lock of its own: a run that finds another still reading skips the list that time. A repository whose updates could not be read is recorded as such and logged as `updates-unread`, as is a list that cannot be read or written, which is then left as it is; neither fails the poll or changes what it sends. A list whose content is damaged, or that was read under other settings in `updates.toml`, is started again. A run that finds `updates.toml` changed while it was reading keeps nothing from that read. A repository with more open pull requests than were read is marked, since some updates may be among the unread ones. Removing `updates.toml` removes the list.

The optional `notify = true` in `updates.toml` enables only `update-red` and `update-stuck`. It defaults to false. The standalone `red-main` format takes effect when the build is deployed. The hourly query also reads the creation time and target branch. For every bot summary, auto-merge state, age and target branch are as of the last hourly read. The first qualifying observation can send immediately, including for a pull request already open when notifications were enabled. An update already reported red on a head commit will not be reported stuck on that head.

The poll keeps observations, pending deliveries, receipt attempts and recipients already told in `poll-updates.json`, under the updates lock. Between hourly reads it checks the observed head, draft status and checks against each ordinary round. Before each bot summary is sent, the clock checks whether a newer ordinary round has saved its results. If so, the notice waits for the next run. A closed or merged pull request leaves the queue. An incomplete read holds the notice, and removing the option, repository or recipient withdraws unsent notices. Stored receipts still settle. A notification ledger that cannot be read or saved fails the run after the ordinary round has been saved. Preview prints the qualifying findings without sending or advancing either file.

### Sending

With `--apply`, each finding is sent once:

- **Standalone messages:** Each `red-main`, `update-red` and `update-stuck` gets its own DM with the repository, kind, link, full commit, checks link and task key. The task key uses the lowercase repository name and is omitted if it exceeds 64 characters or fails dispatch’s name check. The target branch is included when its name passes a conservative ASCII ref check. The recipient can pass the whole message on unchanged.
- **Waiting tasks:** one DM per recipient lists up to 15 task keys with their permitted tags. See [Waiting tasks](#waiting-tasks).
- **Ready tasks:** one DM per absent owner lists up to 15 task keys. See [Ready tasks](#ready-tasks).
- **Idle and silent workers:** each `worker-idle` and `worker-silent` gets its own DM to the dispatching agent; for silence, `worker-silent` first sends one keyed Bellhop wake message (`--session-only --urgency idle`) to the worker's session.
- **Stale pull requests:** one DM per agent and run lists up to 15 of its own. See [Asking the agent](#asking-the-agent).
- **Red reminders:** one DM per recipient and run lists up to 15 due items that are still red. See [Red reminders](#red-reminders).
- **Other findings to an agent:** one Callboard DM from the clock per agent and run, listing up to 15 findings with their links; the rest follow with the next run. A DM starts an agent that is not running.
- **To the room:** a pull request waiting for `maintainer` is one message under its key, so the [alert sender](#alerts) can deduplicate retries. So is the report that the poll has not reached GitHub for an hour, which can also be [copied to agents](#copies-for-agents).
- **To a spore:** a review asking for changes, failed checks or a conflict on a pull request that a dispatched worker [claimed](#claiming-pull-requests) can go straight to that worker's session. See [A spore's own pull request](#a-spores-own-pull-request).
- **Memory:** `poll.json` in the clock's state directory holds what was reported and what still waits to be sent. The first run with no memory remembers what is already true and sends nothing. A file that cannot be read stops the run and is left as it is. Dependency, idle-worker, waiting-task and stale notifications can send on their first qualifying observation.
- **Order:** a message is sent first and remembered after. A crash in between can repeat one DM; it cannot lose one.
- **Still true:** before each run sends, every finding that is still waiting is checked against what GitHub shows now. One that no longer holds (a new head commit, checks passing again, a review that came in, a pull request that became `maintainer`'s alone) is withdrawn, and one that cannot be checked in this run waits without counting as a failure. A withdrawn finding that was never delivered is found again if its cause returns. A finding also follows the config: it is withdrawn when its repository or its recipient is no longer in `poll.toml`. A new lead is told of what is still open (a conflict, failed checks) on the following run, and a red default branch reaches whoever is now responsible and was not told yet; a merge notice the old lead never got is not sent on.
- **Delivery failures of GitHub findings, idle workers and stale pull requests:** a message that could not be sent is tried again on the next two runs. After the third failure it is dropped and the run fails, which the failed-run alert reports. For GitHub findings, an agent outside the [recipient list](#the-recipient-list) counts as such a failure. So does a DM that Callboard stored without handing its ring on. Such a message is never written or rung a second time: each following run asks Callboard for its receipt and counts it delivered once the ring went out, the agent read it, or the ring was held on purpose because the agent is away. A ring that Bellhop still holds waits without counting, and is logged as `waiting` when the message is first sent, and a failed one is not counted while its agent is near a restart or the clock is paused. A receipt that cannot be read counts like a failed ring. A stored message keeps being checked even when its finding stops being true, so a ring that never went out is still reported and a finding that returns is not written twice. If the receipt still shows a failed ring after three runs, the run fails and names the stored message, which the agent finds at its next start.
- **Waiting:** nothing is sent to an agent whose scheduled restart is near, that [`slimemold restart`](#restarting-an-agent-now) is restarting, or while the clock is paused. Both are checked again before each message, so a pause set while a run is sending stops the rest of it. Neither counts as a failure.
- **Unclaimed:** the `owners` are told once, on the third run a pull request is still unclaimed.
- **Faults:** a repository whose answer is refused or makes no sense fails the run, which the failed-run alert reports. The same fault on the next runs is only logged, so a standing fault alerts once.
- **Withheld checks:** when the token may not read the check state of some commits (the paragraph on the token below), the run still reads, delivers and remembers everything else in that repository, treats those commits' checks as unknown, and writes one `checks-withheld` line per such repository, with `commits` for how many commits were affected and no text from GitHub. A commit with unknown checks produces no `red`, `red-main`, `maintainer`, `update-red` or `update-stuck` finding and is not listed as an update with no checks. A `red` or `red-main` notice already told is not forgotten and is not told again, and one still waiting to be sent, as is a `maintainer` or an update notice, waits for as long as the state stays unknown (the other findings of that repository go out meanwhile); all are handled as usual once the state can be read again. A review is still asked for, since unknown is not failed. The first run that meets it fails like any other fault (it is stored in `poll.json` under `faults`), the same fault on later runs is only logged, and the fault clears once a read has none. The preview (without `--apply`) prints the same line and exits 1 on every run that meets it, since it keeps no faults. A commit that is withheld and also has a check suite that could not start counts as failed and is not counted in `commits`. The operator's remedy is to grant the token read access to commit statuses (checks) on that repository.
- **GitHub away:** an unreachable GitHub is a line in the log and the run succeeds. After an hour without any answer the room gets one message.
- **History:** each sent GitHub, idle-worker or stale finding is a row in the run history with its `trigger` ID, so `slimemold trace <trigger>` shows who was told.

Without `--apply` the poll leaves its state untouched and sends nothing. It prints current GitHub findings, including previously reported findings. Idle-worker, task and stale previews omit settled notices.

Up to four repositories are read at the same time, and their answers are then judged one after the other in turn order. Each repository costs one GraphQL query over HTTPS, and more only to page back through merges after a long gap or to inspect failed commits (for cancelled runs, for [runs of a tag](#workflow-runs-of-a-tag) or to [leave a commit status out](#leaving-one-commit-status-out)). Two limits apply, and neither is a deadline for the whole command: no new query is started once the 45 seconds for reading have passed; and each wait on the network is limited to the time that was left when its query started, but at least 0.5 and at most 10 seconds. A query under way can therefore finish after the 45 seconds, and its answer still counts. A repository that was not asked, or whose query fails without an answer at or after the 45-second mark, is printed as `skipped`, and the next run starts with the first of them in turn order. Checking receipts and sending share a further 60 seconds: receipts get the first half, then new messages go out, then the remaining receipts. After that nothing new is started, and receipts not reached are checked first on the next run. A run by a scheduler needs a hard limit from outside.

The query reads the 50 most recently updated open pull requests, and 20 review requests and 20 reviewers' latest reviews for each. Where GitHub has more, the command prints an `incomplete` line for the repository: `more_open` when open pull requests were left out, and `unread` with the numbers of pull requests whose reviews were not all read. It prints no finding for an `unread` pull request, since one would rest on a review it did not see.

The token comes from the environment, `GH_TOKEN_<OWNER>` (the owner in capitals, other characters as `_`) or else `GH_TOKEN`. It is never printed: an error names the variable, and a failure in the request is reported by its kind, without the text the failure carried. A repository GitHub does not answer for, or answers for with a body cut short or larger than 16 MiB, is printed as `unreachable` and does not fail the command. For a missing or malformed token, a refused query, or an answer that is not whole, the repository is printed as `error`, nothing is read from that answer and the command exits 1. An answer is not whole when it carries GraphQL errors beside its data, lacks a field, names checks for a commit other than the pull request's head, or uses a check or merge state this version does not know. A head commit GitHub reports no checks for is a whole answer: it counts as having no checks to wait for. One case counts as failed checks although GitHub reports no check: a commit with a check suite that completed with `STARTUP_FAILURE` for a workflow run on `push` or `pull_request` that is attached to that commit: its automatic CI could not start, usually because a workflow file is broken. That holds for a pull request's head and for the default branch, whatever the other checks say, except for [a run that pushing a tag started](#workflow-runs-of-a-tag). A suite from any other trigger that could not start does not change what GitHub's own checks say: `pull_request_target`, for one, runs in the base repository's context, and a manual or scheduled run is not known to be a gate. Conversely, a head or default branch whose only unsuccessful checks are cancelled counts as still running while one of its own workflows is running and on the first poll that sees it with nothing running; if a later poll still sees the same commit that way, it is reported as failed. A real failure, a workflow that could not start, or a cut-off check list is reported at once. The first 20 check suites of a commit are read. Where the token may not read check suites, GitHub withholds them (single suites or a commit's whole list) and says so; the rest of that answer is still read, and this one case is then not detected for that repository. Every other error beside the data still makes the answer not whole, with one more exception: a token that may not read the check state of a commit (its `statusCheckRollup`). GitHub then answers with that field `null` and a `FORBIDDEN` error whose path names exactly that field, on the default branch's commit (`repository, defaultBranchRef, target, statusCheckRollup`) or on one open pull request's head (`repository, open, nodes, <index>, commits, nodes, 0, commit, statusCheckRollup`). The rest of the repository is read, and each commit named that way has **unknown** checks: not passed, not failed, not running and not absent. A `null` with no error for its path stays "no checks". A `FORBIDDEN` on any other field, any other error type, a path that matches no commit in the answer, or a refused state that came with a value is still an answer that is not whole. If check suites show a start failure on a commit whose state is refused, that commit still counts as failed. This shape is assumed from GitHub's partial-error form; the first run against a repository that withholds it is the proof.

### A spore's own pull request

In a watched repository, a finding the repository lead or claimant would get as the author (`changes`, `red` or `conflict`) is first looked up in the dispatch store. For a shared repository, the poll looks for the claimant and PR together in the dispatch snapshot. If it finds no match or the snapshot is unavailable, the claimant receives the finding directly. A finding already tracked in the worker delivery ledger continues through worker handling. Merges and review requests follow their usual routes. Bot update notifications go directly to the repository lead or selected owner. If the dispatcher is neither the repository’s lead nor a listed owner, these findings and merge notices go to the repository lead in a single-lead repository and to the dispatcher in a shared one.

The worker is written to only when all of this holds in the same run:

- **A harness that can be written to by session:** Pi and Codex. For Claude and Antigravity, the poll sends findings directly to the repository lead or claimant. Claude's messaging frame names no session, so a message could land in a conversation that replaced the one that was checked.
- **One holder, of this lead:** among the attempts that claimed the pull request, exactly one was neither dropped nor has finished; the dispatching agent is the configured `lead` or a listed owner who holds the claim, and its readiness is verified. An ended attempt keeps its claim and does not stand in its successor's way.
- **Still the same processes:** every process pinned at its launch runs with the same start time, and each child still has its pinned parent.
- **One route:** the worker's Callboard handle routes to its verified native session and no other handle does; `hooklinesinker sessions` reports that session under the pinned harness process; `bellhop agents --read-only` has no agent named like the handle or the session; and `bellhop sessions --read-only --session <id>` lists the session once, reachable, unbound and on its harness's own transport.
- **Nothing moved meanwhile:** the dispatch store is unchanged since it was read, and the worker's Callboard handle still routes to its session, alone. Other writes to Callboard do not matter.
- **Not paused, and in time:** the pause is read again just before the send. Workers get a quarter of the 60 seconds for sending, counted from when their turn starts, after the first receipts: no finding is started and nothing is sent after that, and each command is given 5 seconds. What is not reached waits for the next run without counting, and the rest of the time is for everyone else.

Then the clock runs `bellhop send --session-only <session id> <text> --key <key>`, with `--from slimemold-clock` when it runs as the clock. It never wakes or starts anything, and the default urgency waits until the session is idle. The message is one finding with its link, under the same heading as a DM. The key is random, made once per finding and attempt and saved before the send, so a repeat after a crash pushes nothing. A worker is not on the [recipient list](#the-recipient-list): what allows the message is the evidence above, and the lead it would otherwise go to must itself be a recipient.

What the answer decides:

| Bellhop says | The finding |
|---|---|
| `sent` or `confirmed`, to that exact session and under that key | is delivered: a `sent` row with `worker` (its handle) and `key`, which `slimemold trace` links to the Bellhop message |
| `sent` with the detail `outcome unknown` | goes to the lead |
| `pending` or `sending` | waits without counting, logged once as `worker-waiting`; later runs ask `bellhop status <id>` and never send it again |
| `failed` or any other state, a message stored for another target or key, or a warning that the key already holds another message | goes to the lead |
| a usage error, as from a Bellhop without `--session-only` | goes to the lead |
| another error with nothing stored, or no answer | counts as a doubt |

The lead is told at once, logged once as `worker-to-lead` with the `reason`, when the holder was dispatched by another lead, runs on Claude or Antigravity, was dropped, has finished, or has a pinned process that exited; when that is so, or the claim is gone or another attempt holds the pull request, while Bellhop still holds the message; when a pinned process has exited right after the push; and when Bellhop no longer knows a message it held. Every other doubt, including a dispatch store that cannot be read and a check that fails, makes the finding wait for the next run, logged as `worker-deferred` with `reason` and `runs`, and with `worker` when one is known. The third doubt sends it to the lead instead, as `worker-to-lead` with that reason. The count starts again when Bellhop takes the message and when another attempt takes over. Once the lead has it, the worker is not offered it again.

Limits:

- **Both may hear of it.** When the lead is told while Bellhop still holds the message, or because the holder ended around the push, the worker can get it as well.
- **Not handed back.** A finding delivered to a worker that later ends without acting on it is not repeated to the lead. The lead learns of the ended attempt from the dispatch store.
- **Told once per finding.** A finding withdrawn while Bellhop held its message can still reach the worker.

The counts, keys and Bellhop IDs are kept in `poll-workers.json` beside `poll.json`. An entry goes when its finding leaves the queue, also while the clock is paused, and the file goes with the last entry. A file that cannot be read starts empty, logged as `worker-ledger-unread`; then a finding the lead already has can be offered to the worker once more, and a message Bellhop still holds is sent a second time under a new key. When the key cannot be saved the finding goes to the lead unsent, and a file that cannot be written at the end of the run fails the run as `worker-ledger-unwritten`.

### Idle workers

To enable `worker-idle` and `worker-silent`, create `worker-idle.toml` beside `poll.toml` (write it by hand or [install it from the definitions repository](#installing-clock-rules)). An empty file uses both defaults (`idle_minutes = 15`, `silent_minutes = 60`). To change either interval, set a positive whole number of minutes:

```toml
idle_minutes = 15
silent_minutes = 60
```

**Idle workers (`worker-idle`):** the preview shows the project/task key, attempt ID, idle minutes, recipient and trigger (plus `problem` if reported). With `--apply`, the clock sends one standalone Callboard DM to the agent that made the task request. That agent must be on the [recipient list](#the-recipient-list). For example:

```text
widgets/fix-layout (attempt 0123456789abcdef0123456789abcdef) has been idle for 18 minutes.
```

When HooklineSinker reports `activity.problem`, the DM names it (for example `Reported problem: rate_limit.`). The idle check covers verified live workers that have not claimed a PR or reported a finish, drop or retirement: ordinary workers whose pinned processes are intact, and origin-handoff workers whose live native session is reported. After the first install, every Antigravity worker that is already idle without a claimed PR gives one notice. HooklineSinker must list the native session as running and idle with zero subagents. The interval starts at its `observedAt` timestamp. After a notice the poll must see the session working before another idle period can send one. Missing or uncertain evidence sends nothing. An unsent DM is withdrawn if the worker resumes work, disappears, ends, claims a PR or loses its configured recipient. Removing the config withdraws unsent notices. Already stored receipts still settle, including while worker observations are unavailable. Restart windows and a paused clock hold delivery. Each idle period gets one successfully settled notice, but a send whose outcome stays unknown can repeat up to the shared attempt limit. Its queue and record of reported attempts live in `poll-worker-idle.json` in the clock state directory.

#### Silent workers

`worker-silent` covers verified live workers (including workers with a claimed PR) and permanent agents configured in Bellhop that are on the recipient list with a live managed binding, whose HooklineSinker session matches the recorded process and reports `subagents: 0` and either `working`, or `idle` with `activity.problem` equal to `rate_limit` or `error` (not `interrupted`, not plain `idle`). Silence starts at the later of `observedAt` and the `lstat` modification time of `session.transcriptPath` when reported (file contents are never read). Permanent agents that are `away` on Callboard, in a restart slot, or outside a managed binding (such as side sessions) are left alone.

After `silent_minutes` (default 60 in `worker-idle.toml`), the clock records the wake in `poll-worker-silent.json` and sends one keyed Bellhop message (`--session-only --urgency idle`) to the exact session, skipping subscriptions whose pacing `full_until` is in the future or whose known weekly/monthly window is at 100% before reset, and waking at most one target per subscription per round. If no activity occurs past two minutes after the wake, a dispatched worker's dispatching agent receives one Callboard DM 15 minutes later naming the worker, when it went silent, the wake time, and `activity.problem` if present; for a permanent agent, the clock logs `worker-wake-no-effect` and sends no DM. Existing recipient, pause, restart and provider-hold rules apply. `slimemold poll` without `--apply` previews both wakes (`worker-silent-wake`) and lead notices (`worker-silent`). An unreadable `poll-worker-silent.json` is logged and cleared so the next round starts afresh; keeping it separate from `poll-worker-idle.json` lets an earlier build read a default `worker-idle.toml` (without `silent_minutes`) and `poll-worker-idle.json` unchanged (remove an explicit `silent_minutes` line before rolling back).

**Permission prompts:** a dispatched worker that HooklineSinker reports in phase `permission`, with or without active subagents, gives its dispatching agent one `worker-silent` DM after 15 minutes, whatever `silent_minutes` says. The interval starts at the `observedAt` of the first round that sees the phase; a newer permission request starts it again, before or after a DM; other events of the session or its subagents do not move it, and a round that sees another phase ends it. No wake is sent, because a message cannot answer a prompt. HooklineSinker does not tell prompts apart and names only the latest event, so a new request is missed if another event follows it before the next round; it then counts as part of the earlier prompt. Permanent agents at a prompt give none.

**Stalled subagents:** a subagent's prompt disappears from the reported phase when the main session goes on, and a subagent can hang for other reasons. So a dispatched worker that reports `subagents` above 0 also gives its dispatching agent one `worker-silent` DM when no `*.jsonl` file under `<transcript path without .jsonl>/subagents/` has been modified for `silent_minutes`. Turns of the main session do not move that interval; a write by any subagent ends it, so a stalled subagent stays unnoticed while another one writes. No wake is sent for it. The DM can come again for the same subagent after the main session stood at a prompt of its own, was compacted, or was woken for silence. A worker without such files (every harness but Claude Code) counts as active while it reports subagents, and permanent agents give no notice.

**What it cannot see:** harnesses that do not track active subagents report `subagents: 0`, and a long quiet command or subagent can look silent for `silent_minutes`, which is why the first step is a harmless message asking an active worker to keep waiting. Unreadable dispatch or HooklineSinker evidence, or missing/unreadable/future transcript paths, sends nothing.

Both checks run after the ordinary round, each with its own lock, using time left in the poll budget. Five-second activity probes and the usual 12-second Callboard timeout must fit in the remaining budget. Configuration and ledger failures are reported after the ordinary round.

### Waiting tasks

Put `tasks.toml` beside `poll.toml` to notify agents about work they can take, by hand or by [installing it from the definitions repository](#installing-clock-rules). The poll runs its `list_command` as the account that runs the poll, so treat the file as code: a hand-written one is trusted configuration on this machine, and an installed one comes from the reviewed commit named to `sync`, so review a change to it as you would a change to a program. This holds too when you select a different directory with `poll --config`. Both preview and apply invoke the same command. Configure a read-only operation that lists eligible tasks. The recipient reads the task and claims it in the source system. For example:

```toml
list_command = ["/opt/project/bin/list-waiting", "--json"]
area_field = "area"
triage_recipient = "coordinator"
allowed_tags = ["gpu", "design"]

[recipients]
documentation = "editor"
infrastructure = "operator"
```

Each recipient, including triage, must be on the [recipient list](#the-recipient-list) and, on service runs, the installed clock policy. An excluded recipient’s batch stays queued and apply logs `recipient-removed`.

The command must print one UTF-8 JSON object with integer `schema_version` 1 and a `tasks` array. Every item needs a nonblank string `uid` and `key`. The poll looks up `fields[area_field]` in the recipient table and uses the triage recipient for missing or unknown areas. It includes only configured tags from the item's `tags` array. Keys must match `[A-Z][A-Z0-9]{0,15}-[0-9]{1,10}` and allowed tags must match `[a-z][a-z0-9_-]{0,23}`. Each expression matches the entire string. The following DM includes one unnamed task. Its count line appears only when a key fails the check.

```text
Tasks waiting to be taken:
- P-35 [gpu]
- P-36
Tasks that could not be named: 1
```

After the ordinary GitHub, update and idle-worker rounds, the poll reserves a read at most once every ten minutes under a separate lock. It starts the command directly with closed stdin, discards stderr and passes only PATH for executable lookup, HOME for command configuration and LANG for locale. A read needs five seconds left after saving its reservation. If saving it uses up that margin, the command waits until the next ten-minute slot. Each Callboard operation needs another twelve seconds left when it starts. An exit error, timeout, stdout over 1 MiB or invalid response logs a fixed reason, with the numeric status for an exit error. An interrupted or failed read advances only the read-attempt timestamp. Delivery and receipt checks wait for the next successful read. Before sending, the poll reads the sync recipients again, rechecks the task settings that selected the recipient and tags, then checks the clock policy and pause. A change to the task settings holds the queued batch until a successful refresh.

The poll queues the complete successful result before sending. Each run can send one batch of up to 15 tasks per recipient. Receipt checks share the remaining time with new batches, and unchecked receipts go first in the next receipt pass. When only one Callboard operation fits, successive contested rounds alternate between receipts and new sends. Tag-heavy batches are shortened to fit a 60 KiB message budget, and the settings file is limited to 48 KiB so a single task fits. Extra tasks and retries can go on the next run between reads. The same recipient, pause, restart and receipt checks apply as for other clock DMs. A stored DM is checked by receipt. After a task’s third failure the clock logs `gave-up` with the reason `delivery attempts exhausted`. Each batch event records the recipient, affected count and available Callboard message ID. These task errors preserve the ordinary poll exit status. A single crash after posting but before saving settlement can repeat one batch.

The separate `poll-tasks.json` ledger keeps UID digests and recipients, safe pending keys and tags, retry counts and receipt IDs. Titles, bodies, area values and raw command output are never stored or quoted. The ledger is capped at 16 MiB. A damaged ledger or read-attempt file is reported by name and left for repair. A successful read forgets settled and exhausted pairs whose UID has left the list, so its return can notify again. Changing an area's recipient replaces its unsent entry on the next successful read. A DM already stored for the old recipient finishes receipt checking. A task that was already announced is announced once more when a change to the file moves it to another recipient, for example when a new route takes an area from triage. A task whose recipient stays the same is not announced again, even though the file changed. Removing `tasks.toml` turns off the round and leaves its files alone. Preview uses the pending projection between reads and invokes the configured list command when a read is due, without writing poll state or sending a DM. It prints one row per eligible batch and omits tasks already told.

To move a hand-written `tasks.toml` into the definitions repository:

1. Deploy a build that accepts `rules/tasks.toml`.
2. Check that every value of `[recipients]` and `triage_recipient` is on both the [recipient list](#the-recipient-list) and the administrator’s clock policy. An agent missing from a list only delays its own batch in a hand-written file, while `sync` refuses the whole set of rules.
3. Commit the file, byte for byte, as `rules/tasks.toml`.
4. Run `slimemold sync --rules-commit FULL_COMMIT_ID`. Identical bytes install without a flag, and nothing is announced again. If `sync` says the file differs, compare the two before passing `--overwrite-rules`, which applies to every file in the set.

Before rolling back, see [rolling back past an installed `tasks.toml`](#rolling-back-past-an-installed-taskstoml).

### Ready tasks

Install `rules/ready-tasks.toml` or put `ready-tasks.toml` beside `poll.toml` to wake absent owners and to tell a confirmed running owner once when a linked task's last prerequisite clears. The list command decides which tasks are in scope, including any checks for holds or ownership. For example, a read-only command can list the tasks ready to start on a team’s board.

```toml
list_command = ["/opt/example/list-work", "--eligible", "--json"]
owner_field = "assignee"
absent_minutes = 10
```

Add an optional `[pace]` table to hold absent-owner wakes when the owner's rendered launch subscription is paced under `pace.toml`:

```toml
[pace]
priority_field = "priority"
slow = ["high", "max"]
stop = ["max"]
```

When `[pace]` is omitted, ready-task wakes ignore subscription pacing and do not require `pace.toml`, rendered provider history or task priorities. When `[pace]` is present, `slow` and `stop` list the distinct non-empty task priority values allowed at each level (empty lists hold all priorities at that level), `ok` optionally restricts priorities allowed at `ok` (any priority is allowed when omitted), and `priority_field` names the top-level task key holding the priority string (default `"priority"`). For absent owners only, the poll resolves the launch subscription from the rendered Bellhop assignment in `provider-out.engines.json` (never from a harness name, primary engine or past session) and reads cached figures and active pins from `pace.json` without running any external usage command. A rendered provider outside `pace.toml`'s `[subscriptions]` is treated as an intentional unmanaged route and allowed; a stale or missing usage sample without an active pin leaves the standing unknown and unrestricted. A paced task is held without marking, recording an attempt, dropping a stored receipt or resetting the absence timer, and never hitchhikes in a mixed-priority batch; once allowance returns (or the owner switches to an eligible provider), the ordinary wake fires on the next poll if the task and owner still qualify. Missing or invalid `pace.toml`, unreadable `pace.json` or `provider-out.engines.json`, a missing or mid-change rendered assignment (outside `provider-out.json` `waiting`), or a non-string priority value holds only the affected absent-owner wake and reports `ready-task-error` without spending the notice, rejecting the task list or blocking running-owner notices and ordinary absence/deduplication tracking. The running-owner linked-task path is unchanged.

Both preview and apply run the command as the polling account. Review it as code. The poll passes only PATH, HOME and LANG, closes stdin and discards stderr. It allows five seconds and 1 MiB of output. It prints one UTF-8 JSON object with integer `schema_version` 1 and a `tasks` array. Each task needs a unique, stable, nonblank string `uid` and a valid [task key](#waiting-tasks) in `key`. The poll reads the owner from the named field in `fields`, and optionally reads `depends_on` and `waits` lists when present. A non-empty `waits` list keeps the task waiting; a non-empty `depends_on` list with an empty or omitted `waits` list marks a linked task as free. For example, this list can wake `birch` about `DOCS-12`.

```json
{"schema_version": 1, "tasks": [
  {"uid": "a37", "key": "DOCS-12", "fields": {"assignee": "birch"}}
]}
```

The owner must be a configured agent on the [recipient list](#the-recipient-list). A missing or empty owner leaves the task unrouted. For absent owners, the poll counts from the first observed absence of a Bellhop binding; a running or starting session or uncertain presence clears the timer, and the next verified absence starts it again. Set `absent_minutes` to a whole number of at least one. For confirmed running owners (a live Bellhop binding matched to a local running HooklineSinker session and process), the poll notifies once when a linked task newly becomes free, sending directly to that live session with `bellhop send --session-only` so a stale probe never wakes or starts a second session. Plain ready tasks with no prerequisites do not message running owners. On the first successful read with no `poll-ready-tasks-free.json` baseline, already-free linked tasks are recorded as observed without replaying notices to running owners, while existing absence timers, marks and pending receipts in `poll-ready-tasks.json` stay intact. The poll checks the list and presence again before sending and applies the clock policy, pause and restart checks. `slimemold poll` previews the messages without sending or saving observations.

The clock groups up to 15 keys per owner in one notice per run (Callboard DM for absent owners, `bellhop send --session-only` for confirmed running owners). It follows stored receipts and stops after three failed attempts, as for [stalled tasks](#stalled-tasks). Before calling `bellhop send --session-only`, the clock persists the session, exact batch body and idempotency key in `poll-ready-tasks-free.json` so a lost reply resumes that exact request under the same key across polls or restarts without duplicating or cold-waking. If a refreshed view proves an unsent-ID pinned batch is no longer eligible (for example, a task was withdrawn or reassigned, or the recipient was removed), the clock retires that ambiguous pin as `unconfirmed` without sending the stale body or trimming it under the same key; in that rare case a surviving task in the batch is not re-notified (the stalled-task round remains). Each owner gets one notice per task UID while the task stays eligible, across repeated polls, clock restarts and live-to-off transitions. Transient failures before a notice is stored do not consume it. Edits to the key or notes leave the mark intact. A new owner can get an absent-owner wake, and a previous owner keeps their mark if the task returns to them. A successful read that omits a settled task clears its marks in `poll-ready-tasks.json` (preserving cold-only absent-owner wakes if it later returns) while keeping its observed-free entry in `poll-ready-tasks-free.json` so temporary omissions or a further prerequisite on a previously told task do not re-arm its running notice. A pending running-owner message for an unobserved Codex end can delay the ordinary absent wake until Bellhop's 24-hour expiry (an observed session end fails it promptly). A failed command or invalid list reports `ready-task-error` and forgets no tasks. Under `ready-tasks.lock`, `poll-ready-tasks.json` keeps the compatible v1 ledger of absence times, hashed UIDs, marks, pending keys and Callboard receipts, while the bounded sidecar `poll-ready-tasks-free.json` stores observed-free linked UIDs and in-flight Bellhop session requests and receipts. Each state file is limited to 8 MiB. A crash after posting an absent-owner Callboard DM but before saving settlement can repeat one batch.

Removing the installed rule stops the round and leaves its state files and lock in place. Earlier builds with `ready-tasks.toml` support continue to read `poll-ready-tasks.json` and its pending receipts unchanged while ignoring `poll-ready-tasks-free.json`, so binary rollback needs no manual deletion or reset (remove any `[pace]` table from `ready-tasks.toml` before rolling back to a build without ready-task pacing). Older builds without `ready-tasks.toml` support ignore the rule and its state files, including pending receipts. To keep rules installable after rolling back past `ready-tasks.toml` support, remove `rules/ready-tasks.toml` from the definitions repository and its link beside the sync config, then run pinned sync on this build until it reports the rule as `forgotten`. Otherwise the older installer refuses the commit or manifest as described under [Installing clock rules](#installing-clock-rules).

### Stalled tasks

To ask owners about stalled work, put `stalled-tasks.toml` beside `poll.toml`. This rule can be installed from `rules/`. It accepts one setting, a whole number of hours of at least one:

```toml
quiet_hours = 12
```

The poll uses the same [task source](#task-source) as `slimemold work`, reading `work.toml` beside the account's sync config even if `poll --config` selects another poll and rule file. The task must be in a configured in-progress state, have a [valid task key](#waiting-tasks) that identifies only one task for its owner, and belong to an agent of the sync config. Its last update and the owner's idle time must both be at least `quiet_hours` old. The clock counts idle time from the most recent idle `observedAt` across the bound process's running conversations. For an owner with no running session, the clock counts from its first observation of that absence. A verified running session clears that absence even if its activity is unknown; a session that is still starting holds the notice. If presence cannot be verified, the clock sends nothing and keeps the remembered absence; an unreadable `work.toml` or task list reports one error for the round.

A live dispatched worker holds its owner's message unless its own pinned native session is reported idle for the same quiet time. A starting worker or a worker whose activity cannot be verified also holds it. The clock uses the same HooklineSinker report for the owner and workers. Every conversation reported for the same harness, PID and process start time must be stopped or confirmed local and idle for the quiet time.

`slimemold poll` previews the messages without saving anything or sending them. Each owner on the [recipient list](#the-recipient-list) can get one Callboard DM per run. It lists up to 15 task keys, oldest update first, in whole hours, and counts any others for a later run:

```text
From the clock: these tasks are in progress and have not been updated recently.
- P-12: last updated 26 hours ago
- P-19: last updated 14 hours ago
For each task, continue it, mark it blocked with the reason, or close it.
```

The round runs last, using the remaining poll budget. It reads the list once to identify candidates and again with fresh session and worker evidence before each send, if there is time. A task or session that no longer qualifies withdraws the notice. Service sends also check the installed clock policy and are held while paused or near the recipient's restart. The clock logs a trigger per delivered task. It settles a stored message by receipt; failed deliveries are retried up to three failures in total. A delivered or exhausted notice does not repeat for the same task revision. Update times are compared at microsecond precision, so updates within the same microsecond count as one. Only a new task update or a different owner re-arms it, even if the message wakes the owner and the owner goes idle again. The clock changes no tasks.

The separate `poll-stalled-tasks.json` ledger and `stalled-tasks.lock` hold absence times, hashed task IDs, owner and update revisions, delivery marks and pending receipts, with no titles. A successful list read forgets marks for tasks that left the list, left the in-progress phase or changed owner or update time. An unreadable list forgets nothing. A stored message is followed to its receipt even if its task changed. The ledger is capped at 8 MiB. If it cannot be read or written the round reports an error and does not send new messages from that state. A crash after posting but before saving settlement can repeat one batch. Removing the rule turns the whole round off without touching its ledger or lock.

#### Stalled tasks in the digest

The daily digest lists a stalled task after a full day has passed since the owner was told, the poll first found it stalled with its owner outside the [recipient list](#the-recipient-list) or the installed clock policy, or the third delivery failure. The task must still be in progress with the same owner and update time, and its key must identify only one task for that owner. The clock reads the list only for a new digest that is due and has an old enough mark. It reads the ledger without taking the poll lock or changing any marks. Session activity and worker state do not affect this part of the digest. If either the task list or ledger cannot be read, the digest says so without dropping the other sections.

Tasks and pull requests share the existing 300 characters of **Open without progress**. When both report something, 165 characters cover the heading and pull requests, and 135 cover the task lines and their overflow count. A single source can use the whole part. Task lines show the key, owner and days since the last update, oldest update first.

Rolling back to a build with stalled-task polling but without this digest part (for example `b1f1e1d`) needs no cleanup, except for [an installed `tasks.toml`](#rolling-back-past-an-installed-taskstoml), [`work.toml`](#rolling-back-past-an-installed-worktoml) or [`digest.toml`](#rolling-back-past-an-installed-digesttoml), [an installed `recipients.toml`](#rolling-back-past-an-installed-recipientstoml), or [a `link_field` in `work.toml`](#task-source). It omits stalled tasks from newly built digests and retries a saved digest unchanged.

#### Poll rollback

Rolling back to `1c95295` needs no file removal for the clock to keep working, except for [an installed `tasks.toml`](#rolling-back-past-an-installed-taskstoml), [`work.toml`](#rolling-back-past-an-installed-worktoml), [`digest.toml`](#rolling-back-past-an-installed-digesttoml) or [`recipients.toml`](#rolling-back-past-an-installed-recipientstoml). It ignores `stalled-tasks.toml`, `poll-stalled-tasks.json` and `stalled-tasks.lock` and does not send their pending messages. Its rules installer refuses a commit holding `stalled-tasks.toml` (`refused rules entry`) or a manifest listing it (`unknown managed files in manifest`) without changing anything. To keep rules installable on that build, remove the file from the repository and beside the sync config, then sync once on the newer build until it reports the rule as `forgotten` before rolling back.

## Spore task requests

A spore is a coding agent session that works on one task, then exits when the task is done.

From a bound fleet session, record the brief and a model profile for one project task. Without
`spores/levels.toml`, name a profile from `agents_dir/spores/profiles.toml`.

```sh
slimemold dispatch --project widgets --task fix-title --profile routine --brief brief.md
```

To let the lead name a level and Slime Mold choose the profile, put `spores/levels.toml` beside
`profiles.toml`. Give each level a table with one profile per subscription that can serve it.

```toml
[mid]
anthropic = "claude-mid"
openai = "codex-mid"
google = "antigravity-mid"
```

`slimemold sync` checks each name against `profiles.toml` and refuses a missing or invalid profile
or one on a different provider. With this file, `dispatch` requires `--level` for new requests.
An earlier request made with `--profile` can still be repeated with it.

```sh
slimemold dispatch --project widgets --task fix-title --level mid --brief brief.md
```

Slime Mold skips providers that are out and subscriptions whose short window is full. Among the
rest it looks for the most room in the clock's [saved figures](#subscription-pacing). It keeps the
last subscription it chose if it is within five percentage points of the best. Otherwise it takes
the one that resets soonest among those within five points.

An unknown figure ranks last, whatever its last level was. A live pin still sets the level.
Without `pace.toml` or any known figures Slime Mold takes the first available subscription in
the level's order.

At `slow` or `stop` a subscription waits. If every remaining subscription is at one of these
levels, `--priority high` takes the one with the most room. With the default `--priority normal`,
`dispatch` exits 3 without recording a request. It gives the first of the next `day_start`,
the first reset or the end of a hold on an otherwise usable subscription, in the configured
`zone`. When every subscription is out or full, either priority gives exit 3 and the first
time one of those holds ends.

The JSON receipt identifies a waiting request. For a dispatch by level it also gives `level`,
`profile`, `subscription`, `priority` and a short `reason` such as `last choice within 5 points`.
Repeat the command with the same project, task, bound agent, level (or profile) and brief text to
recover the same receipt, even after the figures change. A different request for that project
and task key fails and preserves the original brief. A receipt starts one worker at most. To try a
task again after a failed, dropped or retired attempt, make sure its worker has exited, then
dispatch under a new task key such as `fix-title-2`. The first attempt stays on record. The brief
can contain up to 16 KiB (16,384 bytes) of UTF-8 text. The command copies its text into `dispatch.sqlite3` in the clock state
directory. Each new dispatch also records its timestamp and the calling session's harness, model
and reasoning effort from Bellhop and `hooklinesinker sessions --json` (under a short timeout) in
the optional `request_callers` table. If HooklineSinker is missing, slow or does not report the
session, the dispatch still succeeds with those fields left null. Use `--state-dir DIR` for fixture
requests.

**Rolling back.** An older build ignores `spores/levels.toml` and the optional `request_choices`
table. It reads the saved profile from `requests` and can start the request from its receipt.
Use `--profile` with that name to recover a receipt or to dispatch new work on the older build.

### Which projects a worker profile may handle

Put `projects.toml` beside `profiles.toml` in `agents_dir/spores/` to restrict providers that
train on requests. Use the same names as `dispatch --project`. A project omitted
from the table counts as `client`. With no `projects.toml`, dispatch and start use the existing
profile and level rules alone.

```toml
allow_own_private = false

[projects]
widgets = "open_source"
inventory = "own_private"
catalog = "client"
```

In `profiles.toml`, set `trains_on_requests` for each worker profile. An omitted mark counts
as `true` while the project rules are active.

```toml
[routine]
harness = "pi"
model = "example/model"
effort = "low"
trains_on_requests = false
```

| Project class | `false` | `true` or omitted |
| --- | --- | --- |
| `open_source` | Allowed | Only with public access confirmed |
| `own_private` | Allowed | Only with `allow_own_private = true` (default `false`) |
| `client` | Allowed | Never |

For a training profile on an open source project, give its address in the launcher's
[`spore_sandbox.repositories`](launcher.md#sandbox-dispatched-workers). Slime Mold checks
that repository or the `origin` of the configured local clone through GitHub's API over HTTPS
without a token.
Private repositories, unknown addresses, other hosts, timeouts and inconclusive replies all
refuse the profile. A public repository still needs the explicit `open_source` class. These
checks apply to sandboxed and ordinary workers. The provider can receive the worker's brief,
instructions, messages and tool output alongside the code. Keep material from other projects
out of the brief and the worker's inputs.

`slimemold sync` checks the project file and every worker profile when the policy is active.
If the launcher has a repository table, sync reports project names missing from it. Without a
table, sync accepts any valid project name. A local clone must have one
origin. For a verified public checkout, Slime Mold disables global and system Git configuration
for the clone to prevent URL rewrites. Dispatch checks the selected profile, including when
recovering a receipt. Level selection first removes disallowed profiles, then applies the usual
subscription rules. If the policy excludes them all, dispatch explains why and exits 1 without
recording a request. Each new
worker start reads the files again and repeats the check before launch. The same rules apply to
manual, scheduled and triggered jobs, including retries.

Upgrade every dispatcher and starter before enabling this policy. Older builds ignore
`projects.toml` and reject profiles with the extra `trains_on_requests` key. Before rolling
back, stop using training profiles and remove the new keys from the profiles you keep.

The dispatching lead can start a Codex, Pi or Claude request and advance its startup check from the same bound agent, including after a session restart.

```sh
slimemold spore start --wait RECEIPT
```

With `--wait`, the command advances the handshake until it settles and prints one JSON result. Without `--wait`, it makes one observation; run it again with the same receipt while the JSON `state` is `waiting`. A `ready` result (exit `0`) includes the verified native session ID, meaning the worker joined, received the challenge, and answered before the check settled. When an attempt becomes `ready` on any harness, Slime Mold sends the worker one keyed start notice (`start-ATTEMPT`) through the same verified native session route, telling it that the startup check is done, to send its plan to its lead, and to begin with the brief in that turn (or go on if it has already begun), along with the model ID and reasoning effort stored when the attempt was started (omitted for older attempts that lack stored values). If that notice cannot be sent, the attempt stays `ready` with exit code `0` and `detail` says that the worker was not told to begin and to write to it; retrying `spore start` with the same receipt helps only if Bellhop, Callboard, or Hooklinesinker could not be reached or read, whereas after a Bellhop rejection Bellhop keeps the failed message under that key and the lead writes to the worker directly. For a managed Codex or Antigravity worker that has not ended, Slime Mold also calls `hooklinesinker sessions retain <binding-id> --json` at `ready` for that worker's verified Hooklinesinker binding (Claude and Pi workers get no call), so Hooklinesinker keeps the idle record past its 24-hour expiry. A refused, failing, unsupported (an older Hooklinesinker without `sessions retain`), missing, or timed-out call never fails readiness: the attempt stays `ready` with exit code `0`, `detail` reports why the session was not retained, and running `spore start` again with the same receipt safely tries the retain call again without resending a recorded start notice. A `failed` result (exit `1`) records a terminal failure (for example, a route mismatch or a reliable report past the deadline showing no join, unconfirmed delivery, or an unanswered challenge); do not retry a failed attempt — dispatch a new request if needed. When Callboard, Bellhop, or Hooklinesinker cannot be relied on (warnings, problems, an error, or no answer), no failure is recorded even if the deadline has passed: without `--wait` it exits `1`, and `--wait` keeps retrying for a short grace window past the deadline before exiting `3` with a message naming what could not be read — in both cases the attempt stays `waiting`, so run the command again with the same receipt once the service clears. The first admitted attempt has five minutes to finish its handshake, and a late reliable join after the deadline grants a short window to finish the challenge and answer. A paused or unavailable start policy reports its reason and leaves a new start retryable. An interrupted or uncertain launch keeps the original attempt on retry.

For a new start, the sync configuration supplies the worker's initial working directory, launcher file (or wrapper directory) and harness home (`homes.codex`, `homes.pi` or `homes.claude`). The selected table in `agents_dir/spores/profiles.toml` supplies the harness, model and effort. A Pi profile uses `harness = "pi"` and a `provider/model` value. The launcher passes that model and the profile's effort to Pi as `--model` and `--thinking`. Choose a model and thinking level supported by the installed Pi and its provider. An unknown profile is refused before launch. The worker's role combines `agents_dir`'s `AGENTS.md`, its `APPROVAL.md` if there is one and the spores' `AGENTS.md`. Its per-attempt filename assigns the Callboard handle. The start message opens with that handle and tells the worker to join Callboard if it has not yet, then to end its turn, because the startup check can only reach it between turns; the brief follows below. On a first launch, Slime Mold creates Bellhop’s private runtime directory if it is missing. The worker uses Bellhop's runtime directory and the same clock state under `XDG_STATE_HOME` as the lead. For fixtures, select that state root before recording the request.

A controller advances one receipt with `slimemold.spores.attempt_start.advance_startup(directory, receipt, launcher, call, deadline=..., origin_call=...)`. Pass an absolute Unix deadline in seconds. `launcher` is a function that prepares a `FleetLauncher` for the request and attempt ID. On success the call returns the attempt ID and its current status. If a service command raises an error, retry with the same receipt. A hold on a new start returns a `StartDecision` with the reason. A previously admitted attempt continues its handshake during a hold. Its `Readiness` state is `waiting`, `ready` or `failed`. Retry a waiting receipt to reconcile the original launch and confirm its startup challenge. A ready result records the completed handshake. Supply the process spawner and service command runner for the same environment as the dispatch store. The runner for the installed services is `slimemold.spores.attempt_readiness.session_command`.

For lifecycle fixtures, `slimemold.spores.dispatch.begin_attempt(directory, receipt)` commits one pre-launch attempt ID for an existing request. The call that creates the row returns `created=True` after commit. A retry, including after a lost reply, returns the same ID with `created=False`. The ID lets a caller reconcile an ambiguous start. The preceding build can still read and write requests in a database containing the optional `attempts` table.

A launcher fixture passes its own observed owner and child PID/start pairs to `slimemold.spores.attempt_members.pin_launch(directory, attempt_id, launch_key, started)`. A Pi member has one owner and a null child. A Claude member has a host and its native child. Codex requires both server and terminal, each with a host and child. The operation matches the observations to a stable set of launch records and checks the live process table before storing the member nonces and generations together. Repeating the operation with matching evidence returns the original pins. To recover the historical pins after exit or loss of the start reply, use `recover_launch(directory, attempt_id)`. Both operations use the dispatch writer transaction. A process pin proves which process the attempt owns, not which conversation first ran on it. If two conversations can share a process, even a report with just one visible conversation cannot prove it was the original. Readiness, route verification and shutdown still require independent evidence.

Before marking a new start, the controller checks the installed start policy. A paused or unavailable policy returns the decision and reason in `result.held`. Retry the receipt after the hold clears. A fresh request can take a new deadline. An attempt with a saved readiness exchange keeps its original deadline and outcome. Recovery of a marked start continues during a hold. Each fleet launcher checks the policy again before executing the harness. A launcher refusal after the start marker commits leaves the attempt pending for reconciliation.

The controller commits the initial readiness exchange and the start marker together before invoking the launcher. If the write fails, the caller can retry the same receipt. A retry recovers the original deadline and process pins, including after the controller exits immediately after pinning. The controller checks the saved deadline again after commit. If the deadline has passed by then, the marker stays committed, the launcher receives zero calls, and a retry recovers the same attempt. Supply a `FleetLauncher` with the fixture’s model profiles, absolute role file, runtime directory and process spawner. For Claude, set the launcher's `claude_mcp_config` to the absolute path of Bellhop’s installed or exported `bellhop-mcp.json`. The launcher passes the role file and the saved task brief separately. Only the caller that commits the start marker invokes the fleet launcher. A retry uses the recorded launcher PIDs and start times to verify the Pi process, Claude host and child, or both Codex members. The result contains the attempt ID and its process pins, or `launch=None` while the evidence is incomplete. If the caller loses the launcher reply before saving those generations, the attempt stays pending across retries.

For Codex, pass `slimemold.adapters.codex.codex_spawn.CodexSpawner(directory, cwd, env)` as the `spawn` callable, using the same `directory` as `advance_startup`. Pass the start command as `managed`, or supply `fleet-codex` on `PATH`. Supply tmux 3.2 or newer on `PATH`, the configured `CODEX_HOME`, and `BELLHOP_RUNTIME_DIR` matching the launch plan's runtime directory if the launcher uses it. Use a private runtime directory whose path and contents cannot be replaced by untrusted users, including through filesystem ACLs. The app-server starts separately; the terminal runs on its own foreground tmux server, which is the terminal's recorded launcher root. This keeps ancestry verifiable after the controller returns. Its `.tmux` socket sits beside the Codex endpoint, is never reused, and is removed when the terminal ends normally if the socket still belongs to that launch. The terminal reads its arguments from a private file it removes before executing the launcher. If terminal setup fails after the app-server has started, the controller retains the observed server root, propagates the error, and does not start a second pair for the same receipt.

Pi starts through the launcher, or the `fleet-pi` wrapper if `wrapper_dir` is set, and has the same tmux 3.2 or newer requirement. Its private tmux server is the launcher root, and the Pi process is the only pinned worker process. The launcher or wrapper loads Slime Mold's Pi adapter and starts the native session with the attempt UUID. Retry a lost reply with the same receipt. If the launcher generation was recorded, the retry can verify the original Pi session.

Claude starts through the launcher, or the `fleet-claude` wrapper if `wrapper_dir` is set, and has the same private tmux requirement. A wrapper must run the Claude host adapter described above (`python -I -m slimemold.claude_host`) and forward the native arguments. Select a profile with `harness = "claude"` and the model and effort supported by the installed launcher and available subscription. Slime Mold forwards the values unchanged. It exports Bellhop's packaged `bellhop-mcp.json` into the launch's private state before admitting the start and passes that file with `--mcp-config` and the attempt UUID with `--session-id`. If the Bellhop export is unavailable, the request remains retryable before admission. If the fleet launcher refuses the subscription after admission, the original attempt stays pending under the saved deadline. The controller does not switch subscriptions or providers. The worker explicitly joins its assigned Callboard handle and answers the normal startup challenge. A Claude launch pins both its adapter host and its native child; readiness verifies the child's native session and process generation. For Claude pull-request notices, see [A spore's own pull request](#a-spores-own-pull-request).

A controller refuses an earlier start that has no saved readiness exchange.

An explicitly configured [Antigravity diagnosis profile](origin-handoff.md#configured-startup) on Darwin uses the same `dispatch` and `spore start` commands. It requires the ack-capable fleet launcher and a dedicated, provisioned Antigravity home. It verifies the first native session and its plain-text reply; do not run `spore answer` for this harness. The dispatching lead can observe and independently accept a diagnosis, record a code task's pull requests from the worker's own reply with `spore claim --attempt`, accept the verified merges, recover a finish receipt, and end the worker with `spore close` or `spore retire`. Both send `Ctrl-D` twice into the worker's own terminal when it is idle with an empty input line (dismissing an open quota-limit dialog with one guarded `Escape` first), and verify that the original processes are gone. See the [operator commands](origin-handoff.md#configured-diagnosis-and-exit) and [when they send](origin-handoff.md#ending-a-configured-worker).

After a fixture pins the launch, call `slimemold.spores.attempt_readiness.check_readiness(directory, attempt_id, deadline, call)`. The check uses the saved deadline, or initializes it on the first check of a lower-level fixture. Supply a fixture command runner that returns the JSON responses for Callboard, Hooklinesinker and Bellhop from isolated state. Once the task handle joins Callboard, the check matches its full native session ID to the live Pi process, Claude child or Codex app-server child. It sends the keyed startup challenge with Bellhop’s `--session-only` option, which requires the full native session ID.

From the joined task session, answer the startup check with the attempt ID and challenge in the message:

```sh
slimemold spore answer ATTEMPT CHALLENGE
```

The JSON reply gives the startup `state`, a reason in `detail`, and the native `session` ID. A reply of `waiting` means the answer was recorded and the controller still needs to confirm delivery. Repeat the command from the same session to read the outcome. A reply of `ready` means both the verified answer and delivery confirmation arrived before the deadline. A failed check or an invalid answer exits nonzero.

The command uses the clock store under `XDG_STATE_HOME` (default `~/.local/state`). It calls `answer_startup(directory, attempt_id, challenge, call)`, which checks the caller’s process ancestry, native session and joined handle. Retries reuse the challenge and deadline. To establish current liveness after a completed check, observe the process generations again.

### Ending a dispatched task

From the original dispatching lead's bound session, record a decision to drop an existing attempt:

```sh
slimemold spore drop ATTEMPT --reason "The upstream change made this task unnecessary."
```

The JSON contains `attempt` and `decision`; the reason (up to 16 KiB of UTF-8) stays in the decision
record. Retry with the identical reason to get the same ID, including from the lead's current bound
session after a restart. A different reason, an unbound caller or a different lead, an unknown
attempt, or a new decision for an already finished attempt is refused.

Like `spore answer`, `drop` uses the clock store under `XDG_STATE_HOME` (default
`~/.local/state`). To exercise it in a fixture, put both the dispatch store
(`slimemold/clock/dispatch.sqlite3`) and the Bellhop binding store (`bellhop/bellhop.sqlite`)
under the disposable `XDG_STATE_HOME`.

A drop recorded before admission prevents a later start. After admission, the decision supplies evidence for the worker’s finish report. The finish observer
`slimemold.spores.attempt_drop.observe_drop(directory, task)` matches the attempt, project, task and lead.
The worker's `dropped` finish report references the ID under `decision`.

From the ready worker session, use the decision ID returned to the lead to report a dropped task:

```sh
slimemold spore finish --dropped DECISION --summary 'Withdrawn by lead. Ran on Pi, openai, gpt-example.'
```

Include the harness, provider and model you used in the summary. The command identifies the
attempt from the calling session and checks the decision against the dispatching lead’s record.
It prints the finish receipt as JSON. If the reply is lost, repeat the same command to recover
the receipt. Keep the session available for the controller to close.

For a coding task, the dispatching lead checks the result against the brief and supplies the full set of accepted PRs on the ready attempt. Repeat `--merged` for each PR.

```sh
slimemold spore accept ATTEMPT --merged https://github.com/example/widgets/pull/12
```

The command matches the set to the worker’s PR claims and reads each merge commit from GitHub using the lead’s `gh` login. It records acceptance after confirming the bound lead, task and claims again. An open PR, changed claims, a poll configuration edit during observation or an unavailable observation leaves the task unaccepted. Repeating an accepted set returns its original timestamp even when GitHub is unavailable.

For a diagnosis task, the dispatching lead checks every finding required by the brief against an independently inspected source. From its bound session, it records the complete set on the ready attempt. Each `--diagnosed` takes a finding ID, the checked result and a source reference. The lead determines which findings the brief requires. Together the finding fields can contain up to 16,384 UTF-8 bytes.

```sh
slimemold spore accept ATTEMPT --diagnosed cause 'Timer expired' 'trace.log:4' \
  --diagnosed effect 'Job skipped' 'jobs.log:3'
```

The ready worker reports the same finding IDs and results from its joined session. The source references stay with the lead’s acceptance.

```sh
slimemold spore finish --diagnosed cause 'Timer expired' --diagnosed effect 'Job skipped' \
  --summary 'Verified the timeout and skipped job. Ran on Codex, example-provider, example-model.'
```

The lead can replay identical acceptance to recover its original time. The recorded set is final. A task with a claimed PR requires a coding outcome or a drop. Acceptance closes further PR claims. A later lead drop takes precedence while the task is unfinished. On a matching report, the worker gets the ordinary finish receipt for `spore close`.

For a coding task, once the dispatching lead has recorded the complete PR acceptance, the
ready worker reports each accepted pull request and its full merge commit, not the PR's head:

```sh
slimemold spore finish --merged https://github.com/owner/widgets/pull/12 0123456789abcdef0123456789abcdef01234567 \
  --merged https://github.com/owner/widgets/pull/13 89abcdef0123456789abcdef0123456789abcdef \
  --summary 'Merged both changes. Ran on Codex, example-provider, example-model.'
```

The command canonicalizes the URLs and requires the complete accepted map to match both the report
and the worker's current claimed PRs. A drop recorded before finish takes precedence. The worker's
command does not contact GitHub. Repeat the same report to recover the original finish receipt.

A ready worker fixture calls `slimemold.spores.attempt_finish.finish_attempt(directory, report, call, observe)` to record completion. The caller supplies a `FinishReport` with an outcome, summary and evidence map. Dispatch resolves the attempt from the caller’s process ancestry and verifies its live joined session. The fixture provides the isolated command runner and an independent `observe(task)` adapter, which looks up evidence for the supplied attempt, project, task and lead.

| Report outcome | Evidence the fixture must supply independently |
|---|---|
| `merged` | `PullRequests` lists the assigned PRs and maps their URLs to independently observed merge commits. An open, unverified or unresolved PR keeps the task unfinished. Return no completion snapshot if the full set is unknown. |
| `diagnosed` | `Diagnosis` lists the findings required by the brief and maps each to its independently verified result. A missing result keeps the task unfinished. |
| `dropped` | `Dropped` names the task’s lead and the recorded decision. The report references that decision under `decision`. |

On the first matching report, the operation commits the report and returns its receipt. A retry from the same verified worker with identical content recovers the receipt, even if the original evidence source is offline. A different report for the attempt fails. The receipt records completion.

`spore close` calls `slimemold.spores.attempt_exit.verify_exit(directory, finish_receipt)` to check the processes pinned to that receipt’s attempt. Its `ExitCheck.remaining` lists each original PID and start time still present. A partial Codex pair stays pending. A reused PID with a different start time belongs to a different process. Once every pinned generation is gone, the check saves the result and returns `exited=True`. A fresh controller can recover it from the receipt, even if the process table is then unavailable. While a process remains, `spore close` stores a request for the worker's launcher. It returns `requested` once the request is stored, `accepted` once the launcher has queued a graceful close, and `exited` once exit verification confirms that every pinned generation is gone. Retrying with the receipt recovers the current state.

A launcher host accepts the request in its owner process with `slimemold.spores.attempt_shutdown.accept_pinned_shutdown`. Its callback queues the close with the finish receipt as the idempotency key and coalesces repeats if the acknowledgment was lost. The callback runs under the dispatch transaction and must return before waiting for exit or calling back into the store.

The Codex host uses the launcher roots in the dispatch store to pair the terminal with its own server. To accept a stored finish receipt, the host checks the native transport and all four pinned process generations, then asks HooklineSinker to match the receipt's native session to the pinned server. At the close boundary it checks the paired host connection and process exit watches again. These are separate observations. If observation times out or the store is busy, the next poll checks again. The host drains its own server, then lets the paired terminal host close its own terminal after a clean server exit. A partial pair cannot start a drain; `verify_exit` reports any survivors. If writing the acknowledgment fails after the drain was queued, the host retries the write without sending another signal. The controller may see `requested` followed by `exited` if the processes end before it sees a saved `accepted`.

### Closing a finished spore

From the dispatching lead's bound session, pass the receipt returned by `spore finish`:

```sh
slimemold spore close FINISH_RECEIPT
```

The JSON contains `receipt` and `state`. `requested` means the request is stored.
`accepted` means the worker's adapter queued a graceful close. `exited` means the
controller verified that every original pinned process generation is gone. The command
returns after one check. Retry with the same finish receipt while pending or after a restart.
The current bound session of the same lead can recover the saved result.

The Codex and Claude hosts rely on HooklineSinker's session report to close a worker. While a
request is `requested`, `spore close` and `spore retire` read that report once and print one line
on stderr if it has no record of the session, has problems or cannot be read (for Codex and
Claude), or for Claude and Pi what the report shows it is waiting on (an active turn, running
subagents, pending background tasks or scheduled wakeups with their identifiers when reported for
Claude, or an idle wait).

For a finished Claude worker whose close has stayed `requested` across clock runs for ten
minutes (`attempt_close_nudges.first_seen_at`), `clock-nudge` checks that the pinned processes,
callboard handle, and HooklineSinker session are still alive and idle with no running subagents,
then sends one session-only Bellhop message (`--from slimemold-clock`) asking it to do nothing
and end its turn so the host receives a fresh `Stop` and `idle_prompt`. It runs after alerts
and the digest within a bounded per-run budget, sends at most once per finish receipt, keeps
the same key (`close-<finish_receipt>`) when the send outcome is unknown, rotates the key after
a definite rejection up to three attempts before giving up, and leaves existing dispatch tables
unchanged so older builds still read the store.

For a finished, accepted sandboxed worker whose close was requested through a finish receipt
(and whose `spore close` returned `requested`, `accepted`, or `pending` before the worker
ended), each applied clock tick (`slimemold tick --apply`) checks whether all pinned worker
processes are gone and then runs the same checkout verification and removal automatically, so
the checkout folder is removed without calling `spore close` a second time. Dropped workers,
failed starts, workers still running, and workers whose exit cannot be verified keep their
folders. If a local safety check refuses (for example unpushed commits, uncommitted changes, or a
changed directory identity), the folder is left in place and reported once in the clock's log
(`spore-checkout-cleanup` with `status: "retained"`), recorded in the additive
`attempt_checkout_cleanups` table so later ticks do not repeat the check or log entry while
older builds still read the store; a later manual `spore close` can still remove it once fixed.
Transient origin-clone failures are retried across up to three ticks before being reported once
as `retained`. Because verification clones the origin in the clock's child environment (without
extra credentials), a private origin that the account's Git configuration cannot read fails the
clone, is reported once as `retained` after three ticks while leaving the folder in place, and
can be removed afterwards with `spore close` from a session with access. Cleanup runs after the
rest of the tick under a single-sweep lock and one per-tick time budget (30 seconds) covering
candidate selection, exit checks, and Git verification; if the budget expires before removal
begins, nothing is deleted and the next tick retries (a candidate that uses up the full
budget rotates behind other candidates and is reported once as `retained` after three tries,
while remaining removable by `spore close`), and a removal already under way finishes cleanly.

The Pi adapter checks for a receipt while the dispatched session is idle. It checks the
pinned process and native session before requesting its own graceful shutdown. A dispatched
Pi spore stays in its original native session. Pi declines in-process switches and forks for
that session because they can overlap receipt closure. Reloading the original session preserves
the close request. A quick exit can move the receipt from `requested` directly to `exited`
before the acknowledgment is saved.

The Claude host observes authenticated native hook events. A completed `Stop` must affirm that background tasks and scheduled wakeups are empty. The host then waits for the original session's subsequent `idle_prompt` notification, which Claude normally emits after about 60 seconds of inactivity. Intervening activity, including `SessionEnd`, invalidates the earlier evidence. This delay allows sibling Stop hooks to continue the turn. The host then checks the pending finish receipt, both pinned process generations, the idle session with zero subagents reported by HooklineSinker and its own child within a bounded observation deadline. If the task registry is unavailable, the Stop evidence is missing, or no idle notification arrives, the close stays requested. A queued native hook, missing evidence or a different session withholds closure. The host requests shutdown of its own native child using the same termination mechanism as the existing Claude exit adapter, and acknowledges the receipt separately from exit verification. If the acknowledgment write fails, it retries the write without requesting another shutdown.

A configured Antigravity worker has no adapter: the command itself ends the idle worker with two guarded `Ctrl-D` presses when the prompt is empty with a visible cursor behind `>` and matching rules (dismissing an open Antigravity quota-limit dialog with one guarded `Escape` first when all close checks pass, never sending Enter or text), verifies exit (including a reused PID owned by another account when the kernel reports a different start time), and prints `pending` or `exited` with a reason; if an error follows after the exit was claimed or sent, it still prints its JSON alongside the stderr error and exits `1`. See [Ending a configured worker](origin-handoff.md#ending-a-configured-worker).

Close supports Codex, Pi, Claude and configured Antigravity workers and uses the same clock and Bellhop stores under `XDG_STATE_HOME`
as `spore drop`. Only the dispatching lead can close a known finish receipt.
Use a clock state directory where only the launcher user and trusted administrators can modify the store, including through filesystem ACLs.

### Retiring an unfinished spore

From the dispatching lead's bound session, pass the **attempt ID** from `spore start`:

```sh
slimemold spore retire ATTEMPT_ID
```

For a configured Antigravity worker the command ends the idle worker itself; see
[Ending a configured worker](origin-handoff.md#ending-a-configured-worker). The rest of this
section covers the other harnesses.

This records a retirement request for one ready, pinned Codex, Pi or Claude launch. It does not send a
message, wake the worker, or ask it for another turn. The registered Codex host checks the
same process generations, paired terminal, and native session as for `spore close` before
queuing a graceful drain. The Pi adapter polls while idle, verifies its pinned process and
native session, and requests its own graceful shutdown once the current turn has ended.
The Claude host uses the same positively settled Stop, subsequent idle notification, native
session and pinned generation checks as finish closure. A busy Claude worker remains
requested until its own work settles and the idle notification arrives. The command never
escalates to a forced stop. If the attempt has already finished, `spore retire` refuses and names
its finish receipt for `spore close`.

A dispatching lead can also retire a pinned attempt after a terminal startup failure.
This requires a launch started with failed-start retirement support. The Pi and Claude
launchers assign the native session UUID before startup, so the adapters can verify it
even if the worker never joined Callboard. For a failed Codex startup, retirement can
only verify exit. The launcher pins the terminal and server processes but does not
record the thread it created. A subsequent Callboard join identifies a thread on the
server. While any pinned generation is alive, the command refuses a drain. Once all
have gone, it records the independent exit with `queued: false`. A pending startup
remains ineligible.

The dispatch inventory preserves `readiness: failed` and reports the separate
`failed_start_retirement` state. An earlier drop remains visible. Older versions can
read the same database and omit this additional outcome.

Retry with the same attempt ID to recover the same retirement receipt, including after a
lost reply or a lead restart. The JSON contains `attempt`, `receipt`, `state` and `queued`:

| State | What was recorded |
|---|---|
| `requested` | Request saved; no close acknowledgment or verified exit. |
| `accepted` | The host or adapter queued the graceful close, but the original processes have not all been verified gone. |
| `exited` | The controller independently verified that every original pinned process generation is gone. |

`queued` reports whether an acknowledgment was saved, even after exit. For example,
`exited` with `queued: false` does not attribute the exit to the request. An incomplete
process snapshot cannot verify exit. If the check fails after the request was saved,
the command exits nonzero, prints the saved receipt and its last known state, and tells
you to retry the same attempt ID.

**The Codex or Claude host or Pi adapter must support retirement at launch.** A session started
with an older build reads only finish-close requests. Upgrading the CLI leaves retirement
`requested` while that session is running. The same state covers a busy Pi or Claude session or
a host or adapter still verifying the original launch. There is no fallback that resumes,
replaces, or forces the worker to stop.

Retirement is not a drop, an acceptance, or a finish. The dispatch, original session,
claimed PRs, and any earlier evidence remain on record. A clock with retirement support routes
new PR findings for those claims to the lead; previously sent or stored Bellhop messages are not recalled.

On a shared repository, if a claim committed to the dispatch store but was not yet saved to
`claims.json`, the poll can recover the recipient for failed PR checks, conflicts, and
requests for changes from the retired attempt. This does not rewrite `claims.json`,
assign reviewers, or change who is notified about the default branch. A claimant already
recorded in `claims.json` keeps those PR findings. If differently cased keys disagree,
the poll reports `claims-ambiguous` and uses only an exact-key claim, if present. If
dispatch evidence cannot be read, it reports `dispatch-unread` and continues polling
without inferring a retired lead. Before sending a recovered finding, the poll rechecks
claims under the same lock as the claim writer. If busy, it leaves the notice queued
without charging a retry. GitHub reads and reconciliation of stored clock messages
run outside this lock.

If finish committed first, use `spore close FINISH_RECEIPT`. If retirement committed first,
it prevents a new finish, claim, acceptance, or drop for that attempt. An identical claim
can only be replayed by the original live worker. A retirement receipt cannot be used with
`spore close`.

Retirement checks the lead and dispatch against the two stores under the same XDG state
root. Use private, launcher-owned stores; symlinks under that root cannot substitute one
fleet's store for another. This is a CLI ownership check, not an isolation boundary
against software that can write those stores as the launcher user.

### Claiming pull requests

From the ready worker session, say which pull requests belong to the task as you open them:

```sh
slimemold spore claim https://github.com/owner/widgets/pull/12
```

It prints `{"attempt": "...", "repo": "owner/widgets", "number": 12, "status": "claimed"}`, with
the repository in lower case. The caller is found as for `spore finish`, and the claim is kept in
the clock store's `dispatch.sqlite3`, bound to the attempt. The pull request must be in the
watched repository whose name matches the task's project. The installed `poll.toml` must name
that repository and rejects duplicate repository names across owners. The dispatching lead can
accept the merge even when another agent leads or owns the repository. For shared repositories
the same command records the dispatching lead in `claims.json` for the poll. Before a first claim,
GitHub must confirm the pull request was opened by the configured `dev` account at or after the attempt’s
earliest recorded launcher start; if the evidence is unavailable, try again. This time comparison
relies on the machine and GitHub clocks agreeing. It uses the same GitHub token environment
variables as the poll. If GitHub reports that the repository has no pull request of that number,
the claim is refused with `GitHub found no pull request owner/widgets#12`. A shared-repository pull request already claimed
by any agent is refused, except that a lead who asks its Antigravity worker with `--attempt` may
have claimed it first. This check cannot distinguish a lead’s own
pull request or another worker’s pull request opened after the attempt started, so a worker can
still claim one by mistake.
If interrupted while recording a shared claim, the same ready worker can retry to complete it, or its
dispatching lead can record it with `slimemold pr claim`. Other agents are refused by `pr claim`
while the attempt holds it; if `claims.json` already names another owner (for example from an older
build), the retry is refused and that owner receives the findings. A claim interrupted under an older
build may need the manual correction below.
Claiming again answers `already-claimed`. A pull request another attempt holds is refused, and so is a new one once the attempt has finished or its lead has
dropped it. `slimemold.spores.attempt_pulls.claimed_pulls(db, task)` returns the claimed URLs and
`pull_holder(db, repo, number)` the task that holds one; a finish check that uses them reads
the set again inside its own write, because a claim can arrive while it looks up evidence.
The URLs have the form `https://github.com/owner/widgets/pull/12`, lower-case repository and
no trailing slash, whatever spelling the worker or `poll.toml` used; compare against that form.

An Antigravity worker cannot run this command. Its lead runs `slimemold spore claim --attempt ATTEMPT`, which asks the original conversation and accepts each new pull request that is open or already merged (refusing merely closed ones, and leaving already-merged ones out of `claims.json` so a shared repository's poll sends no notices about them; an entry the lead made earlier stays); see the [configured code task](origin-handoff.md#configured-code-task).

`slimemold pr claim <url>` does the same for a repository that has a `lead`, so a worker and an
agent use one command for "this pull request is mine". There its `--config` only decides that
the repository has a lead, and `--state-dir` is not used.

The claims are what the worker says is its own. They do not show that the list is complete,
and there is no command to give one back. A manual correction of a shared-repository claim must account for both the attempt row and the dispatching lead’s entry in `claims.json`. See [A spore's own pull request](#a-spores-own-pull-request) for who receives the findings.

### Listing dispatches

```sh
slimemold spore list --json [--state-dir DIR]
```

Prints one JSON document with `schema_version` (`1`) and `dispatches`, one entry per recorded request in `dispatch.sqlite3` (ordered by insertion). The command is read-only: it never creates or modifies the store, and a missing store returns `{"schema_version": 1, "dispatches": []}`. Brief text, challenges, tokens and process IDs are omitted.

Each entry carries:

- `project`, `task`, `receipt` — the request identity.
- `attempt` — the attempt ID, or `null` if the dispatch was never started.
- `session` — the native session ID once bound, or `null`.
- `caller` — `{"agent", "harness", "model", "effort"}` for the session that ran `slimemold dispatch`.
- `profile` — the profile named by the lead or chosen at dispatch.
- `level`, `subscription`, `priority`, `reason` — the original choice from `request_choices`, present for dispatches by level.
- `worker` — `{"harness", "model", "effort"}` recorded when the attempt started.
- `dispatched_at`, `started_at`, `accepted_at`, `exited_at` — Unix timestamps in seconds from stored records (`request_callers`, process/origin start records, acceptance records, and origin shutdown or retirement records).
- `outcome` — the stored state, derived solely from `dispatch.sqlite3` without inspecting live processes:
  - `waiting`: request recorded in `requests` with no row in `attempts`.
  - `starting`: row in `attempts`, startup check neither verified nor failed, and no end recorded.
  - `ready`: startup check verified (`attempt_readiness` or `attempt_receipt_exchanges` has `delivered=1`, `answered=1`, `failure IS NULL`) with no acceptance, drop or retirement recorded; this records that startup completed, not that the worker process is still alive.
  - `merged`: acceptance recorded with outcome `merged` (`attempt_acceptances` or `attempt_origin_merges`).
  - `diagnosed`: acceptance recorded with outcome `diagnosed` (`attempt_acceptances` or `attempt_origin_diagnoses`).
  - `dropped`: drop decision recorded in `attempt_drops`.
  - `failed`: startup failure recorded (`attempt_readiness.failure`, `attempt_origin_starts.failure` or `attempt_receipt_exchanges.failure`).
  - `retired`: retirement recorded in the attempt retirement tables without acceptance, drop or startup failure.
- `pulls` — pull requests claimed by the attempt as `{"repo", "number"}` ordered by repository and number.

`null` means the value was not recorded or does not apply; nothing is guessed from agent configuration or current profiles. Older requests recorded before `request_callers` existed have `dispatched_at` and caller `harness`/`model`/`effort` as `null` (with `started_at` still shown where an attempt started); older attempts recorded before `attempt_start_engines` existed have worker `model` and `effort` as `null`; harnesses whose HooklineSinker report carries no effort (such as Codex and Antigravity, where effort is part of the model name) have caller `effort` as `null`.

### Reading dispatch attempts for health

Call `slimemold.spores.attempt_snapshot.read_snapshot(clock_dir)` before observing launch files and processes. It reads a consistent inventory from `dispatch.sqlite3` and returns `version` and `attempts`. A cleanly absent store returns an empty inventory with the version `{"incarnation":"absent","revision":0}`. An initialized empty store has a version of its own. An unreadable, inconsistent, changing or unsupported store returns `None`. A sidecar without its database also makes the evidence unavailable.

The dispatch store uses SQLite's default rollback journal. A writer that opens with `BEGIN IMMEDIATE` can take its lock and still fail at `COMMIT` with `SQLITE_BUSY` while a reader holds the database. A write that must land, such as recording a finish, opens with `BEGIN EXCLUSIVE` and retries within a time limit.

Each row names the task as `project/task`, the attempt ID, the launch key (agent, harness, launch ID), and the pinned members by role. Each member carries its nonce and the PID and start time for its owner and child. Pi uses a null child. Before pinning, the launch key is null and the members map is empty. `start_marked` records a durable launcher start intent. `state_at` is null except when `state` is `finish_requested` and an acceptance row exists, in which case it holds `accepted_at`. A finished or exited attempt also includes `finish_receipt` with its finish receipt. A retirement adds a separate `retirement` field (`requested`, `accepted`, or `exited`) without changing that projection or making the attempt eligible for workload cleanup through finished-dispatch evidence.

Each row also carries `lead`, the agent that dispatched the task, and `pulls`, the pull requests the attempt claimed with `spore claim`, as `{"repo": "owner/widgets", "number": 12}` with the repository in lower case, ordered by repository and number. `pulls` is empty before the first claim, and a finished or dropped attempt keeps its claims. They say who holds a pull request, not whether that session still runs. A claim with an invalid repository or number, or one whose attempt is missing, makes the whole snapshot unavailable. `dropped` is true once the lead recorded a drop for the attempt, which the `state` does not show before the attempt finishes.

The `start` field is null until a launcher records its intent. It then contains `agent`, `harness`, the stored `token`, and `roots` keyed by launcher role. Each recorded root gives the launcher PID and start time. A partial Codex launch may have only a server root. If spawning raises before the launcher persists the roots, the map can be empty even while the server is running. For Codex the token is the eight-character launch ID. For Pi and Claude it is the full attempt ID in hex, which corresponds to the native UUID. Their member files have a separate launch ID.

The `readiness` field is `unobserved` when no readiness row exists, `pending` while the exchange is incomplete, `failed` after a recorded failure, or `verified` after confirmed delivery and answer. The adjacent `readiness_deadline` is the row’s absolute deadline in Unix seconds, or null when no row exists. A consumer can recognize an expired pending exchange by comparing its observation time to this deadline. Only verified readiness publishes a native session ID. Reading these fields leaves launcher and readiness records untouched, including after a deadline passes.

| State | Evidence |
|---|---|
| `unknown` | Readiness has yet to establish ownership, or it failed. The native session ID is null. |
| `live` | A delivered startup challenge and verified answer identify the full native session at readiness. Health must match current processes independently. |
| `finish_requested` | A durable finish receipt exists. Processes can still be running during shutdown. |
| `verified_exit` | Exit verification recorded all pinned process generations gone. |

After collecting health evidence, compare `read_version(clock_dir)` with the original snapshot’s entire version. A failed read or different token gives incomplete coverage. The recheck reads file metadata only and is meaningful after a successful snapshot. Treat the token fields as opaque and compare for equality. An atomic replacement changes the file identity. Commits from older writers, in-place rewrites, and WAL changes also invalidate the token. The reader opens SQLite only on private copies, leaving source files and sidecars untouched. The producer returns unavailable if SQLite cannot checkpoint the entire copied WAL, including when a reset leaves unused frames at its end. The database and WAL together must fit within the 64 MiB snapshot limit. Restore a WAL database and its matching sidecars together with writers stopped.

## Jobs

Jobs run autonomous dispatched workers on a cron schedule, on new items from a trigger command, or by hand with `slimemold job run`. They reuse [spore levels](#spore-task-requests), [the launcher](#the-launcher), sandboxed checkouts, readiness, close, [alerts](#alerts), and [run history](#run-history), without adding a separate daemon or changing the clock script. Job attempts use `requests.lead = "job-<name>"` and are hidden from lead-facing readers (`worker-idle`, `work`, `poll`).

### Defining jobs

Put job definitions under `jobs/` inside `agents_dir` (defined in `config.toml`). Without `jobs/`, nothing changes.

```text
<agents_dir>/
  jobs/
    AGENTS.md
    <name>/
      job.toml
      brief.md
```

- `jobs/AGENTS.md` is required whenever `jobs/` exists and supplies the shared role layer for every job worker. It must be a non-empty regular file (not a symlink).
- Each subdirectory `<name>` is a lowercase fleet name up to 60 characters and cannot collide with a permanent agent named `job-<name>`.
- `brief.md` is a non-empty UTF-8 regular file up to 16 KiB.
- A bad `job.toml`, `brief.md`, or unavailable level stops only that job and alerts once per distinct error without blocking valid jobs or failing the clock tick.

Fields in `job.toml`:

```toml
level = "mid"
project = "widgets"
priority = "normal"
limit = 30
cron = "0 9 * * 1-5"

[trigger]
command = ["/usr/local/bin/check-inbox", "--json"]
every = 5
```

| Field | Required | Meaning |
|---|---|---|
| `level` | yes | Level from `spores/levels.toml`; Antigravity profiles are excluded in this version (a level whose only usable profiles are Antigravity is rejected) |
| `project` | yes | Lowercase project name; selects `[spore_sandbox.repositories.<project>]` when sandboxed |
| `priority` | no | `"normal"` (default) or `"high"` (dispatches through `slow` / `stop` pacing holds) |
| `limit` | yes | Positive integer time limit in minutes (`>= 1`) from startup readiness |
| `cron` | one of `cron` or `[trigger]` | Five-field local-time cron schedule |
| `[trigger].command` | one of `command` or `after_job` | Non-empty argv list executed directly without a shell |
| `[trigger].after_job` | one of `command` or `after_job` | Lowercase name of another valid job whose settled runs feed this job (cannot reference itself; cannot be combined with `at_once`) |
| `[trigger].every` | with `[trigger]` | Positive integer polling interval in minutes (`>= 1`) |
| `[trigger].at_once` | no | Positive integer (`command` triggers only): each new item gets a run of its own, at most this many runs of the job at the same time; without it, one run at a time receives all new items. Cannot be combined with `cron` or `after_job` |
| `[trigger].min_items` | no | Positive integer (`after_job` triggers only, default `1`): wait until at least this many unread settled upstream runs exist before starting a batch |
| `[trigger].max_wait_minutes` | no | Positive integer (`after_job` triggers only): start a smaller non-empty batch once the oldest unread settled upstream run is at least this many minutes old |
| `[trigger].max_items` | no | Positive integer (`after_job` triggers only, `>= min_items`): cap each batch to at most this many oldest settled upstream runs |

### Running, triggers, and results

**One process per run.** `slimemold job run <name>` starts a single run, waits for readiness, monitors the worker until it finishes or hits `limit`, cleans up the checkout, and exits `0` on `succeeded` (or on `--resume` with `"status": "already_watched"` when another live watcher owns the run), `2` if the job is already running (`skipped` / busy) or `paused` / `unavailable` (`--as-clock`), `3` if deferred by subscription pacing, `1` on `failed`/`forced`/error, or `130` on interrupt. When `slimemold tick --apply` (including `--as-clock`) finds a scheduled slot or trigger due, it creates the run in `dispatch.sqlite3` and spawns a detached watcher (`slimemold job run <name> --resume <run_id> ...`). If a watcher dies mid-run, the next applied tick restarts a watcher from `dispatch.sqlite3` alone—even while the clock is paused or after `job.toml` changes or is removed.

**Triggers.** On `[trigger].every`, the clock runs `command` directly with closed stdin, only `PATH`, `HOME`, and `LANG` in its environment, a 30-second timeout, and a 1 MiB stdout cap. Due trigger jobs run after cron schedules within a shared 60-second per-tick budget, ordered oldest-checked first (by `last_checked_at`, then job name); triggers deferred by the budget keep their `last_checked_at` and run first on the next tick. While starts are paused, or while a job has an active run or live pinned processes from a prior attempt (or process liveness cannot be verified), trigger commands are not run and no `skipped` row or history event is recorded (`last_checked_at` stays unchanged). The command must print a JSON array of objects, each with a unique non-empty printable string `"id"` (`NaN` and `Infinity` are rejected). Items not already recorded in `job_trigger_items` are written to `<state_dir>/jobs/<name>/inputs/<run_id>.json` and passed in the worker's start prompt. Items are marked handed over only when the worker files a result via `slimemold job finish` (including with `--failed`), which also clears any prior failure count. If two runs carrying an item end `failed` or `forced` without filing a result, the item is recorded in `job_trigger_items` and given up, noted in the run reason and alert.

**One run per item (`at_once`).** With `[trigger].at_once`, a trigger job works through a queue: each poll that finds new items starts one run per item, at most `at_once` runs of the job at the same time, each run's input file holding only its one item. A job definition that combines `cron` with `at_once` is refused with a plain sentence, because a schedule slot has no item to pick. This suits feeding small tasks from any source to a cheap or local model, with nobody dispatching them:

```toml
level = "low"
project = "widgets"      # used for items that name no project of their own
limit = 240

[trigger]
command = ["/usr/local/bin/next-tasks"]
every = 5
at_once = 4
```

Items may carry an optional `"project"`, a lowercase project name that overrides the job's `project` for that run alone, so the run's sandboxed checkout is cloned from `[spore_sandbox.repositories.<that project>]` and the project's dispatch rules apply. An item whose `"project"` is not a valid name is rejected once with a `slimemold-job-item-<job>-<digest>` alert and a `job-item-error` history event, is recorded in `job_trigger_items` as given up, and stops no other item; an item naming a project with no configured repository fails through the run's normal start failure (one run alert) instead. While a run is active for an item — including after a watcher crash or a clock restart — that item is not offered to another run; items beyond `at_once` stay new and start as runs end. Each run keeps its own time limit, warning, forced end, second try, checkout cleanup, and alert, all per item: the two-failure give-up and hand-over on a filed result count per item by itself. When fewer than `at_once` runs are active, the trigger command is asked again even though runs of the job are active; when all slots are taken it is not asked, and its `last_checked_at` stays unchanged so it runs as soon as a slot frees. A pacing hold on the level starts nothing and loses nothing: no item is handed over, and the next poll repeats them. By hand, `slimemold job run <name>` on such a job polls the trigger itself, starts a run for the next new item, and reports `skipped` with `no new trigger items` (exit `2`) when there is none; with all `at_once` slots busy it refuses with the busy message instead.

**Downstream batching (`after_job`).** A trigger job can consume settled runs of another job directly from `dispatch.sqlite3` instead of running a trigger command:

```toml
level = "mid"
project = "widgets"
limit = 30

[trigger]
after_job = "worker-queue"
every = 5
min_items = 4
max_wait_minutes = 60
max_items = 8
```

On `[trigger].every`, the clock reads `job_trigger_items` joined with `job_runs` for `after_job` without spawning a trigger command. The upstream job must define `[trigger]`; upstream runs without trigger items (such as manual `job run` invocations) are not passed on. Every ended upstream run (`ended_at IS NOT NULL`) in state `succeeded`, `failed`, or `forced` whose items were settled in `job_trigger_items` — both runs that filed a result and runs that exhausted their retries without one — is eligible once (`skipped` and `missed` runs are ignored, and runs already handed over to the downstream job are excluded), ordered oldest first by `(ended_at, run_id)`. A downstream batch starts once at least one unread run exists and either `len(unread) >= min_items` (default `1`) or `max_wait_minutes` has elapsed since the oldest unread run's `ended_at`; with `min_items > 1` and no `max_wait_minutes`, a smaller remainder waits indefinitely. On first start, `after_job` sees the upstream job's entire un-handed-over history, so setting `max_items` is advisable; when `max_items` is set, at most `max_items` oldest runs are included in one batch and the rest wait for later ticks. Each entry in the downstream run's input file has the shape `{"id": "<upstream_run_id>", "item": "<item_key>", "project": "<project_or_null>", "result": "<result_path_or_null>"}` (`item` is `""` for an upstream run that shared several items). Downstream hand-over and the two-failure give-up rule work identically to command triggers, keyed by the upstream `run_id`.

**Result and auto-close.** A job worker writes its output to a regular UTF-8 file (non-empty, up to 512 KiB, not a symlink) and runs:

```sh
slimemold job finish --result /path/to/result.md [--failed] [--state-dir PATH] [--json]
```

If the worker runs in a sandboxed checkout, write `--result` outside the git checkout (for example under `$TMPDIR`), and grant the sandbox policy read access to `<state_dir>/jobs/` so the worker can read `Trigger input file` and `Last result file` (alongside the paths needed by `slimemold` commands). `job finish` records the result text and close request in `dispatch.sqlite3`. The watcher materializes the file at `<state_dir>/jobs/<name>/results/<run_id>.md`, waits for the worker to exit gracefully (nudging an idle Claude worker after 30 seconds, capped by both 120 seconds and the run's limit plus grace, or 60 seconds after finishing if an overdue run was not yet warned), cleans up the checkout (`accepted = true` only on success), and passes that file path to the next run as `Last result file`. When a result was filed, it always stands (`succeeded` or `failed`) even if close must force-end the worker or force-end leaves processes behind, cannot confirm exit, or is refused (`end_kind` records `forced_close`, `still_running`, `not_observed`, or `refused`). Clean forced closes emit `"forced_close": true` and `"end_kind": "forced_close"` without alerting on success; `still_running`, `not_observed`, and `refused` skip checkout cleanup and alert even when `state` is `succeeded`.

**Limits, overlap, catch-up, and retries.**

- **Time limit & forced end.** Once `started_at + limit * 60` passes, the watcher sends one warning message giving the worker 60 seconds to finish. If no finish was filed after grace, the watcher verifies process ownership and Bellhop bindings, closes the private tmux pane, and terminates the detached Codex app-server and surviving verified `(pid, started_at)` processes (`SIGTERM`, then `SIGKILL` after grace). Any uncertainty fails closed and terminates nothing.
- **Never twice.** Without `at_once`, at most one active run (`starting`, `running`, `finishing`) per job may exist, and scheduled, triggered, and manual starts also check pinned processes of prior attempts (recent 10 plus any with `end_kind` in `still_running`, `not_observed`, `refused`), failing closed if the process table cannot be read. With `at_once`, an item is in at most one active run at a time, and the prior-process check is per item: a live leftover process from an item's earlier run keeps only that item from starting, never the other items. A manual `job run` on an item that has already been handed over refuses with a busy message. A due schedule slot or manual `job run` blocked by live prior processes is recorded as `skipped` (exit `2` for manual `job run`) without alerting; a due schedule slot while a run is active is also recorded as `skipped`, while triggers wait silently without running their command or recording a `skipped` row.
- **Late rather than lost.** Missed schedule slots during downtime, pause, or pacing holds remain pending and run once conditions clear. If another slot arrives first, the superseded slot is recorded and alerted as `missed` (collapsing multi-slot gaps into one `missed` row) and the latest slot runs.
- **Start retry.** If startup fails before readiness, the watcher verifies try 1 processes exited (force-ending pinned processes if needed), cleans up try 1's checkout, and retries once as try 2 within the 300-second startup deadline before failing.

**Alerts and inspection.** Faults (`failed`, `forced`, `missed`, or any run with `end_kind` in `still_running`, `not_observed`, `refused`) and definition, availability, or trigger errors emit alerts through `alerts.toml` (`slimemold-job-<run_id>` for runs, `slimemold-job-{def,avail,trigger}-<job>-<digest>` for definition, availability, and trigger errors, `slimemold-job-item-<job>-<digest>` for a rejected trigger item; nothing on clean `succeeded`, `forced_close` `succeeded`, or `skipped`) immediately when `alerts.toml` is configured, with pending/retry delivery on `slimemold nudge --as-clock --apply`. Job lifecycle events (`job-started`, `job-finished`, `job-start-retry`, `job-limit-warned`, `job-definition-error`, `job-trigger-error`, `job-item-error`, and `job-schedule` / `job-trigger` on availability errors) are appended to `history.sqlite3`, and `slimemold spore list --json` tags job attempts with `"kind": "job"`, `"job"`, and `"job_run"`.

```sh
slimemold job list [--config PATH] [--state-dir PATH] [--json]
slimemold job show <name|run_id> [--limit N] [--config PATH] [--state-dir PATH] [--json]
slimemold job run <name> [--config PATH] [--state-dir PATH] [--json] [--resume RUN_ID] [--as-clock]
```

`job list` and `job show` are read-only and never create or initialize `dispatch.sqlite3` if it is absent. Both name how many runs of a job are active and which item each has: the JSON adds `active_runs` (a list, each entry with an `item`) beside the single `active_run`, the text table gains an `ACTIVE` column and an `Active:` line, and each run row names its item (and, in `job show <run_id>`, the project it selected). `job list --json` and `job show <name> --json` omit `"result"` (keeping `"result_path"`) and avoid loading `result_text` blobs; pass a 32-hex run ID to `job show <run_id> --json` to read `"result"`.

#### Rolling back past jobs

Without a `jobs/` directory under `agents_dir`, nothing changes. `dispatch.sqlite3` keeps `PRAGMA user_version = 1` with additive `job_*` tables only (`job_runs`, `job_run_attempts`, `job_schedule_state`, `job_trigger_state`, `job_trigger_items`, `job_trigger_item_failures`, `job_error_alerts`), plus two additive columns on `job_runs` (`item_key`, `project`) for per-item runs and one widened CHECK on `job_error_alerts.kind` (an `item` kind beside `definition` and `trigger`) for rejected items, and leaves all existing tables unchanged; older builds keep reading and writing every table, their kinds being a subset.

If you roll back to an older Slime Mold build while a job run is in progress:

- The older build ignores `jobs/` and all `job_*` tables, so no new job runs start, a killed watcher is not restarted, and `limit` enforcement does not run.
- `slimemold job finish` does not exist on the older binary, so an in-flight worker trying to file its result will fail.
- `poll_idle` (`worker-idle`) on the older build still excludes `job-<name>` unless a real permanent agent or configured recipient shares that literal name.
- `slimemold spore list` on the older build shows the attempt under `caller.agent = "job-<name>"`.
- `attempt_close_nudge` in `nudge --as-clock --apply` still nudges an already-finished Claude worker via `attempt_shutdowns` and `attempt_finishes`.
- `leftover-alerts` (if enabled) may flag a finished-unclosed job session after 6 hours because the watcher is no longer present to clean up or record its exit.

Rolling back is only safe once no run of the job is active, and what happens before that depends on how far back you go:

- **A build from before jobs** ignores `jobs/` and every `job_*` table, as the list above describes. The file opens; nothing starts; nothing is counted.
- **A build that knows jobs but not `at_once`** rejects an `at_once` job definition as invalid, so its clock starts no new run for the job. The watchers of the still-active item runs do start (watchers are matched by run, not by definition) but cannot load the definition: they fail their runs with `job definition unavailable` — one failure against each item, and the same fate on the next run gives the item up for good. If you also put the old definition (without `at_once`) back in place, that build understands the job again but not the items: it starts whatever the trigger offers as one shared run in the job's default project, ignoring the items' projects.
- **A build that knows jobs but not `after_job`** rejects an `after_job` job definition as invalid, so its clock starts no new run for that job. `after_job` adds no SQLite tables or columns, so `dispatch.sqlite3` remains unchanged and fully readable by older builds. Draining any active downstream run and removing the `after_job` definition while on an older build keeps the store clean until rolling forward again.

So drain the job first, in this order: make the trigger offer nothing more (have it print `[]`), wait until `slimemold job show <name>` lists no active run, then change the version and **take the job's definition away** until you are back on the newer build. A build that knows jobs but not `at_once` picks the job's latest result without looking whose item it was, so a job of the same name there, with `at_once` taken out, would hand one project's item result to a run in the default project; whoever needs a job without `at_once` on the older build gives it a new name. With the definition away, the drained file is safe for both kinds of older build: the file opens, nothing starts, and nothing is counted (the additive columns, the redefined active index, and the widened alert kinds are all older-build compatible, whose own `CREATE ... IF NOT EXISTS` statements no-op); a build from before jobs needs no such care because it never reads the job at all. Rolling forward again migrates the file in place, and putting the definition back resumes normally.

## Watches

A locally running, verified named session can register a temporary one-shot watch for a built-in read-only condition (`pr-merged`, `release-published`, or `installed-version`) and then exit. `slimemold tick --apply` evaluates due `installed-version` watches, expires overdue watches, and delivers notices; configured `slimemold poll --apply` evaluates due GitHub watches (`pr-merged` and `release-published`) in a bounded tail after ordinary poll work using its existing read-only GitHub tokens, storing only results without sending. Once a watch matches, expires, or reaches consecutive check errors, `slimemold tick --apply` persists one terminal verdict (or delivers the one stored by `poll --apply`) as one keyed notice to the same named recipient through Bellhop (`bellhop send --wake --key ...`), waking the recipient if it is offline and respecting pause, recipient, restart-window, and provider-hold policies. Built-in watches only send that one notice; they do not run custom caller commands or modify external task trackers.

### Configuring watches

Watches are **off by default**. To turn them on, place a regular local file `watches.toml` (not a symlink) beside `config.toml` (by default `~/.config/slimemold/watches.toml`):

```toml
enabled = true
min_interval_seconds = 60
max_interval_seconds = 86400
default_interval_seconds = 300
max_ttl_seconds = 604800
check_timeout_seconds = 15
tick_budget_seconds = 30
max_checks_per_tick = 10
max_deliveries_per_tick = 10
max_active_watches = 64
max_active_per_owner = 16
max_history_entries = 256
max_consecutive_errors = 5
max_delivery_attempts = 5
retry_delay_seconds = 300
allowed_repos = ["example/widget"]

[version_sources.widget]
command = ["/usr/local/bin/widget", "--version"]
prefix = "widget "
```

- Without `watches.toml` (or with `enabled = false`), `slimemold watch` refuses without creating state and `slimemold tick` leaves watches inactive.
- `allowed_repos` lists the `owner/name` GitHub repositories that `pr-merged` and `release-published` watches may query. GitHub watches require configured `slimemold poll --apply` with read-only `GH_TOKEN_<OWNER>` or `GH_TOKEN` in the poll environment; both checks query `https://api.github.com/graphql` directly through Slime Mold's GitHub client (`gh` is not invoked) and never fall back to ambient CLI logins, caller tokens, or child process credentials. When the poll token for a repository is absent, empty, or syntactically invalid, `poll --apply` makes no GitHub request and defers that watch with a fixed token-free diagnostic without charging a check, error, or batch slot, so watches for repositories with read authority still run and restoring the token before expiry allows the deferred watch to run. Without configured applied `poll` and valid read authority before expiry, GitHub watches stay pending until `slimemold tick --apply` expires them.
- `[version_sources.<name>]` defines trusted installation commands for `installed-version` watches. `command[0]` must be an absolute path without `..`; callers choose only the configured source name and exact expected version string, never an executable or arguments.

### Caller boundary and CLI

```sh
slimemold watch add pr-merged --repo OWNER/NAME --pr NUMBER [--interval SECONDS] (--expires-in SECONDS | --expires-at TIMESTAMP) [--json]
slimemold watch add release-published --repo OWNER/NAME --tag TAG [--interval SECONDS] (--expires-in SECONDS | --expires-at TIMESTAMP) [--json]
slimemold watch add installed-version --source NAME --version VERSION [--interval SECONDS] (--expires-in SECONDS | --expires-at TIMESTAMP) [--json]
slimemold watch list [--all] [--json]
slimemold watch show WATCH_ID [--json]
slimemold watch cancel WATCH_ID [--json]
```

- **Caller verification:** Every `slimemold watch` subcommand derives the calling agent from the live local Bellhop binding database (schema 3 or 4), kernel process ancestry (`/bin/ps`), matching process start time, direct harness-or-shell lineage, and the installation's configured named agents and recipient list (`recipients.toml` or `clock_recipients`). Supported named sessions on Pi, Claude Code, Codex (`app_server_pid`), and Antigravity (with terminal sandbox disabled) are accepted. Unbound callers, forks, side sessions (`SLIMEMOLD_SIDE_SESSION`), stale or ambiguous bindings, unknown agents, agents outside `clock_recipients`, and dispatched workers (spores and job workers recorded in `dispatch.sqlite3`) are refused before any watch state is written.
- **No caller overrides:** Watch commands do not accept owner, delivery target, executable, config path, or state directory flags. `list`, `show`, and `cancel` operate only on the verified caller's own watches; `list` and `show` are read-only and never create `watches.sqlite3`.
- **Same-user trust boundary:** Verification relies on live local process and binding evidence within the local OS user account; it does not provide OS-user isolation between unsandboxed processes running as the same user.

### Built-in checks, verdicts, and delivery

- **`pr-merged`:** Evaluated during `slimemold poll --apply` via a fixed read-only GraphQL query against `https://api.github.com/graphql` for the exact repository and pull request number. `OPEN` and unmerged `CLOSED` pull requests stay `pending`. Only `MERGED` with a verified matching URL, non-zero 40-hex `mergeCommit.oid`, and timezone-aware `mergedAt` passes (`passed`).
- **`release-published`:** Evaluated during `slimemold poll --apply` via a fixed read-only GraphQL query against `https://api.github.com/graphql` for `release(tagName)` on the exact repository and tag. An explicit null release (without GraphQL errors) or draft release stays `pending` until expiry; only a published non-draft release with a matching tag, matching repository URL, and timezone-aware `publishedAt` passes (`passed`). Missing required fields, null or mismatched URLs, and malformed published evidence are check errors, never pending or success.
- **`installed-version`:** Evaluated during `slimemold tick --apply` by running the configured `[version_sources.<name>]` command with closed stdin, minimal environment (`PATH`, `HOME`, `LANG`), timeout, and output cap. A valid single-line version differing from the target stays `pending`; an exact match passes (`passed`).
- **Errors, expiry, and no raw output:** Unavailable tools, attempted HTTP/network failures (such as rejected tokens or unreachable endpoints), timeouts, malformed responses, and target mismatches are check errors, never success. Reaching `max_consecutive_errors` produces `failed` with a fixed error code. Missing, empty, or syntactically invalid poll tokens are deferred before any request without charging checks, errors, or batch slots, leaving those watches pending until read authority is present or `slimemold tick --apply` expires them. Wall expiry is rechecked before and after each check and enforced against in-flight checks so reaching `expires_at` produces `expired` (a check crossing `expires_at` cannot pass) without treating expiry truncation as a budget deferral or check error. Notices and diagnostics never include raw command stdout/stderr, tokens, credentials, or untrusted external text.
- **Delivery, policies, receipts, and fault boundaries:** One terminal verdict (`passed`, `expired`, or `failed`) and its fixed notice body are persisted in `watches.sqlite3` before any delivery attempt, and settled, notifying, or cancelled watches are never evaluated again. `poll --apply` only stores check results and never sends or wakes anything; `tick --apply` performs all watch deliveries. Temporarily held notices (`provider-held`, `restart-window`) are skipped without charging delivery slots or retries so other eligible recipients are still served. When a recipient is removed from `clock_recipients`, its active watches retire to `cancelled` and its pending notices retire to `settled` (`delivery_state = "failed"`) without sending when next visited on a due check, delivery, or expiry, releasing their live capacity. Delivery sends one keyed Bellhop notice (`bellhop send <owner> <notice> --wake --key slimemold-watch-<id>-<attempt>`) and reconciles receipts with `bellhop status` before retiring the watch:
  - **`delivered`:** A validated `confirmed` or `read` receipt, or a normal `sent` receipt (without `outcome unknown`), settles the watch as delivered without retry.
  - **`unconfirmed`:** When Bellhop already holds a stored message ID whose receipt remains `pending`/`sending` past `max_delivery_attempts` status polls, is `sent` with detail `outcome unknown` (or `outcome unknown; ...`) and does not advance to `confirmed`/`read` within `max_delivery_attempts` status polls, or exhausts `max_delivery_attempts` status lookup retries (including transport errors, empty/unknown-ID status replies, or a pre-reserved retry budget exhausted after an interruption), Slime Mold never allocates another key and never resends; it retires the watch as `delivery_state = "unconfirmed"` while preserving the terminal verdict, stored message ID, and key, because Bellhop may still deliver or have delivered that message.
  - **`failed`:** Reserved for confirmed Bellhop `failed` receipts (retried up to `max_delivery_attempts` with incremented attempt keys), send transport errors that exhaust retries before obtaining a verified message ID, or recipients removed from `clock_recipients`. If a reply is lost after Bellhop stores a message, the retry reuses the exact same `--key`, recipient, and body so Bellhop returns the stored message without routing a duplicate.

#### Rolling back past watches

Watches keep dedicated private state in `<state_dir>/watches.sqlite3` and `<state_dir>/watches.lock` (mode `0600`) and do not modify `dispatch.sqlite3`, `poll.json`, or `history.sqlite3` schemas. Rolling back to an earlier Slime Mold build leaves existing clock ticks, jobs, and polls unaffected; the older build ignores `watches.toml` and `watches.sqlite3` and does not expose `slimemold watch`.

## Open work

`slimemold work --json` prints one JSON document that says, for every permanent agent of the installation, what it has open: its tasks from a task source, its open pull requests from the [pull request list](#pull-request-list), the workers it dispatched that are running, and whether its session is alive. It is meant for a view that reads nothing else. It writes no state, takes no lock and sends nothing. Every source is read when the command runs. The poll collects [what waits for the maintainer](#what-waits-for-the-maintainer) beforehand and the clock saves the [subscription figures](#subscription-pacing) on each tick.

```sh
slimemold work --json
```

`--config` names the [sync config](#sync-agent-definitions) (default `~/.config/slimemold/config.toml`). `poll.toml`, `work.toml`, `pace.toml` and [`stale-pulls.toml`](#stale-pull-requests) are read beside it. `--state-dir` names the clock state directory, which holds `pulls.json`, `parked.json` and `dispatch.sqlite3`, and `--as-clock` reads the clock's own config and state. When it cannot find or read the clock's LaunchAgent, `warnings` says so, since the document may then differ from what the clock sees. The command exits 0 with the document even when sources are missing or unreadable. It exits 1 with one line on stderr when the sync config or its agent definitions cannot be read, or when `--as-clock` is combined with another location.

```json
{"schema_version": 1, "generated_at": 1766400000, "stale_after_days": 5, "warnings": [], "subscriptions": null,
 "sources": {
   "tasks":    {"status": "ok", "read_at": 1766400000},
   "pulls":    {"status": "ok", "read_at": 1766399700},
   "workers":  {"status": "ok", "read_at": 1766400000},
   "sessions": {"status": "ok", "read_at": 1766400000}},
 "owners": [
  {"name": "lead-a", "group": "leads", "kind": "managed",
   "session": {"state": "idle", "since": 1766390000, "title": "Fix the list"},
   "counts": {"in_progress": 0, "blocked": 1, "for_maintainer": 0, "pulls": 1, "workers": 1, "stale": 0},
   "tasks": [{"key": "P-12", "title": "Document retries", "state": "blocked", "phase": "blocked",
     "hold_reason": "waits for P-9", "link": "https://example.com/retries", "updated_at": 1766300000, "for_maintainer": false, "stale": false,
     "step": 1, "waits_for": [{"key": "P-9", "title": "Add retries", "state": "doing"}], "project": "widgets", "pull_state": null}],
   "pulls": [{"repo": "owner/project", "number": 12, "url": "https://github.com/owner/project/pull/12",
     "title": "Add the list", "state": "open", "agent": "lead-a", "head": "<sha>", "checks": "passing",
     "conflict": false, "created_at": 1766300000, "updated_at": 1766390000, "closed_at": null,
     "closed_by": null, "closing_comment": null, "merged_at": null, "merged_by": null,
     "answers": {"maintainer": false, "look_closer": true},
     "maintainer_text": "No — routine", "look_closer_text": "Yes — the query",
     "waiting_for": {"kind": "reviewer", "who": "alder"}, "stale": false, "parked": null}],
   "workers": [{"project": "project", "task": "add-list", "profile": "mid", "state": "running",
     "since": 1766395000}]}],
 "unowned": {"count": 1,
   "counts": {"in_progress": 0, "blocked": 0, "for_maintainer": 1, "pulls": null, "workers": null, "stale": 0},
   "tasks": [{"key": "P-15", "title": "Choose a name", "state": "ready", "phase": "other",
     "hold_reason": null, "link": null, "updated_at": 1766399000, "for_maintainer": true, "stale": false,
     "step": null, "waits_for": [], "project": "widgets", "pull_state": null}]},
 "projects": [{"name": "widgets", "owner": "lead-a", "repos": ["owner/project"]}]}
```

Times are Unix seconds, and an absent value is `null`. Shown text is cleaned as in the pull request list; titles, project names and `waits_for` fields are cut to 140 characters and hold reasons to 1,000. A task's `link` is never cut or cleaned: it is exactly what the tracker holds, or `null` when that is empty, is not text, is over 500 characters, or contains whitespace or an unprintable character, which includes control, direction and invisible ones. It can be any text, such as a URL or a file path, so check it before opening it.

`projects` lists each entry of `[projects]` in `work.toml` in the order written there, including projects without open tasks, or `[]` when the table or `work.toml` is absent or unreadable. Each entry carries `name`, `owner`, and `repos`: the repositories of `poll.toml` whose `lead` is that owner or whose `owners` name it, in `poll.toml`'s order (`[]` when none match or `poll.toml` is absent, and `null` when `poll.toml` cannot be read).

`providers` says which [providers are out](#when-a-provider-runs-out). The list `out` gives each with `provider`, `until`, `since` and `by`. The fields `moved` and `waiting` name the agents on their alternative and those that cannot start. `nightly` gives the [nightly places](#moving-agents-at-night) when present. The `status` of `providers` is `ok`, or `unreadable` with `null` for the outage fields.

`subscriptions` holds the same [weekly figures and levels](#subscription-pacing) as `slimemold pace --json`. Without `pace.toml` it is `null`. If the file cannot be read, it is `null` and `warnings` says so.

### Sources

`sources.<name>.status` is `ok`, `unconfigured` (tasks only) or `unreadable`, and `read_at` is `null` unless it is `ok`. When a source is not `ok`, its lists are `[]` for every owner, its counts are `null` (never 0), and `warnings` names it in one fixed sentence that carries nothing from the failure. A `work.toml` that cannot be read has a sentence of its own, apart from the one for its command. An unavailable session source gives `"session": null`.

| Source | Unreadable when | `read_at` |
|---|---|---|
| `tasks` | `work.toml` cannot be read, or its command fails, times out, prints too much or prints something else. Without `work.toml` it is `unconfigured`. | the time of the run |
| `pulls` | the poll is off, `poll.toml` cannot be read, `pulls.json` is missing or damaged, or none of its repositories has been read yet | the oldest `read_at` among its repositories |
| `workers` | the dispatch store is damaged, over 64 MiB or changes while it is read, or processes cannot be listed. No store yet means no workers. | the time of the run |
| `sessions` | Bellhop's bindings cannot be read, or the session reporter cannot be run, exits nonzero or does not answer in protocol 1 | the time of the run |

When some repositories of the pull request list have never been read, or a read was cut short, `pulls` stays `ok` and one warning says so: the rows and counts may then lack pull requests.

### Owners

`owners` lists every agent of the sync config, by name, and then the `extra_owners` of `work.toml` in their order. An agent with nothing open is still listed. `kind` is `managed` or `extra`. `group` is the name of the directory the agent's definition directory sits in under `agents_dir` (`leads` for `agents_dir/leads/lead-a`), and `null` directly under `agents_dir` and for an extra owner. An extra owner that has an agent's name is skipped, and one warning names it.

- **`session`.** `state` uses the words [`slimemold sessions`](#at-the-terminal) prints: `working`, `idle`, `compacting`, `permission`, `not running` and `unknown`. Any other word shows as `unknown`. `since` is the reporter's `observedAt`: the time of its latest report of that state, which for a working session is the last report and not when the work began. `since` and `title` can be `null`. An extra owner's session is looked up by its name among the sessions without an agent definition, which that command lists after the agents. With none under that name it is `not running`, or `unknown` when reading the processes, session reporter or Callboard roster reported a problem; with more than one it is `unknown`.
- **`tasks`.** What the task command returns, in its order, and nothing else. `state` is the tracker's own word and `phase` is its reading through `work.toml`: `in_progress`, `blocked`, `other`, or `unknown` when the tracker gives no state. `for_maintainer` is `true` when the task carries `maintainer_tag`. `stale` is `null` when no threshold is configured or `updated_at` is unknown, and otherwise `true` once the update is at least `stale_after_days` days old. A blocked task that has a hold reason is never stale. `step` is a whole number from `step_field`, or `null` when absent or not a whole number; lower numbers come first and equal numbers run side by side. `waits_for` lists up to 20 unfinished tasks this one waits for, each with `key`, `title` and `state` (`[]` for none, `null` when the list command says nothing about it). `project` is the task's project name, or `null` without one. Every task also has `pull_state`: the `state` in the [pull request list](#pull-request-list) of the pull request its `link` names (the address matched without case, ignoring a suffix that starts with `/`, `?` or `#` after `/pull/<number>`), or `null` when the task has no link, its link is not a GitHub pull request address, or the list holds no row for it — because the list cannot be read, its repository is not one the poll reads, the pull request was not opened by `dev`, or it was closed or merged longer ago than the 14 days the list keeps. An incomplete list may lack the row, as [Sources](#sources) warns.
- **`pulls`.** The owner's `open` and `draft` rows of [`slimemold pulls --json`](#pull-request-list), each with its `repo`, those whose `agent` is this owner. A row has every member it has there, so a member added to that list appears here too. `waiting_for`, `stale` and `parked` mean what they mean there; why `stale` is `null` is said only in that list's `warnings`, which are not repeated here.
- **`workers`.** The workers this owner dispatched that have started and not exited. `state` is `starting` while the startup check is pending, `running` once it has passed, and `closing` when a finish or retirement is recorded or a failed start still has processes. `since` is the start of its earliest process, or `null` before one is recorded. A worker none of whose processes still run is left out, whether or not its exit was recorded. A dropped task whose worker still runs stays listed.
- **`counts`.** `in_progress`, `blocked` and `stale` count tasks. `stale` is also `null` when no threshold is configured. `for_maintainer` counts the tasks tagged for the maintainer and the pull requests whose `waiting_for.kind` is `maintainer`. Without a task source it counts the pull requests alone; when tasks or pulls are unreadable it is `null`.

`unowned` holds the tasks whose owner is missing or is not a listed owner. `count` is how many there are. `counts` is as for an owner, with `pulls` and `workers` `null`. `tasks` holds at most 50 of them: those for the maintainer first, then blocked ones, then the rest.

### Task source

The command names no task tracker. It runs a command you configure in `work.toml` beside the sync config (write it by hand or [install it from the definitions repository](#installing-clock-rules)). A dangling link is reported as unreadable, not unconfigured.

```toml
list_command = ["/usr/local/bin/team-list", "open"]
owner_field = "assignee"
hold_field = "hold_reason"
link_field = "link"
step_field = "step"
in_progress_states = ["doing"]
blocked_states = ["blocked", "waiting"]
maintainer_tag = "for-maintainer"
decision_tag = "needs-decision"
parked_tag = "on-hold"
confirm_tag = "try-it"
push_tag = "only-push"
asked_by_field = "requester"
detail_field = "instructions"
answer_command = ["/usr/local/bin/team-answer"]
answer_fallback = "lead-a"
text_command = ["/usr/local/bin/team-show"]
stale_after_days = 5
extra_owners = ["liaison"]

[projects]
widgets = "lead-a"
```

Only `list_command` is required. `owner_field`, `hold_field`, `link_field` and `step_field` name members of a task's `fields`. Without one, every task is unowned, has no hold reason, has no link or has no step. `decision_tag`, `parked_tag` and `confirm_tag` name optional tags in a task's `tags` that classify what a waiting task needs from the maintainer (`needs` in [`waiting_for_maintainer`](#what-waits-for-the-maintainer)). `asked_by_field` and `detail_field` name fields for [trial answers](#answering-a-trial). `answer_command` and `answer_fallback` configure how to record them. `text_command` prints one task's text, for the [pushes](#pushes) it names. `push_tag` names an optional tag for a task that asks the maintainer for nothing but those pushes: once all of them are done, its item leaves the waiting list too. `extra_owners` lists names, in the form of agent names, that own tasks or have a session without being agents of the sync config. `[projects]` maps task project names (non-empty, single-spaced, printable text of at most 140 characters) to their owner (in the form of an agent name), in the order they appear in `work --json`'s top-level `projects` list. A key this list does not name, or a word in both state lists, makes the file unreadable. Builds before `link_field`, `step_field`, `[projects]`, `decision_tag`, `parked_tag`, `text_command` or `push_tag` therefore cannot read a file that has them: add a key after deploying a build that knows it, and remove it before rolling back.

The command runs directly with closed stdin, only `PATH`, `HOME` and `LANG`, five seconds, at most 1 MiB of output and 5,000 rows. It prints one JSON object whose `schema_version` is the integer 1:

```json
{"schema_version": 1, "tasks": [
  {"uid": "9f1c", "key": "P-12", "title": "Document retries", "state": "blocked",
   "project": "widgets", "updated": "2026-12-20T09:30:00+01:00",
   "fields": {"assignee": "lead-a", "hold_reason": "waits for P-9", "link": "https://example.com/retries", "step": 1},
   "tags": ["for-maintainer"],
   "waits": [{"key": "P-9", "title": "Add retries", "state": "doing"}]}]}
```

Each task has the strings `uid`, `key` and `title`, with a non-empty `uid`. `state` (a string), `project` (a string), `updated` (an RFC 3339 time with an offset), `fields` (an object), `tags` (an array) and `waits` (an array of objects with strings `key` and `title`, and optional string `state`) are optional, `null` in any of them is the same as leaving it out, and other members are ignored. A missing `updated` means the age is unknown; one that cannot be read is also counted in one warning. A `step` that is not a whole number, an unusable `project`, or an unusable entry of `waits` gives `null` or is skipped without making the whole list unreadable. One malformed row, or two different rows with one `uid`, makes the whole list unreadable. Any tracker that prints this shape works, including one that prints only `uid`, `key` and `title`: what it lacks shows as `null` or `unknown`.

### What waits for the maintainer

`work --json` has one more top-level member, `waiting_for_maintainer`: one list of everything that waits for the `maintainer` of [`poll.toml`](#github-poll). The [daily digest](#daily-digest) opens with the same list.

```json
"waiting_for_maintainer": {"complete": true, "problems": [], "items": [
  {"kind": "pull", "key": "owner/project#12", "title": "Add the list",
   "url": "https://github.com/owner/project/pull/12", "owner": "lead-a",
   "since": "2026-12-20T08:30:00Z", "reason": null, "needs": null},
  {"kind": "wait", "key": "P-12", "title": "Document retries", "url": null, "owner": "lead-b",
   "since": "2026-12-21T10:05:00Z", "reason": "waits for Ada to choose", "needs": "decision"},
  {"kind": "pull", "key": "owner/project#13", "title": "Bump urllib3 from 2.2 to 2.3",
   "url": "https://github.com/owner/project/pull/13", "owner": "lead-a",
   "since": "2026-12-23T07:15:00Z", "reason": null, "needs": null, "bot": "dependabot"}],
 "snoozed": [
  {"kind": "pull", "key": "owner/project#15", "title": "Defer cleanup",
   "url": "https://github.com/owner/project/pull/15", "owner": "lead-a",
   "since": "2026-12-22T09:00:00Z", "reason": null, "needs": null,
   "until": "2026-12-26T08:00:00Z", "snoozed_at": "2026-12-25T18:00:00Z"}]}
```

Items are ordered oldest first, and one without a time comes last. `key` is unique in the list. `since` is an ISO 8601 time in UTC.

| `kind` | What it is | `since` |
|---|---|---|
| `pull` | An open, non-draft pull request that requests the maintainer's review, whoever opened it, in any repository the poll's token can see, and every row of [`slimemold pulls`](#pull-request-list) that waits for the maintainer. One in both is one item. Archived repositories are left out. In a repository the poll watches, pull requests whose checks fail or run are left out until checks pass. In a repository the poll does not watch, pull requests with failing checks are kept with `reason` stating that checks fail and nobody is assigned. Pull requests whose check state is unknown or absent are kept. | when the review was last requested from that login; `null` for a request to a team only, or a row no review was requested for |
| `task` | A task with `maintainer_tag` in the [task source](#task-source), in any state its command lists | when the clock first saw it waiting |
| `wait` | A task in one of `blocked_states`, without that tag, whose hold reason contains one of the maintainer's names | when the clock first saw it waiting |

`owner` is the agent that has the pull request or the task, or `null`. `url` is the pull request's address, or the task's `link` when that starts with `http://` or `https://`. `reason` is the task's hold reason (at most 1,000 characters, including an ellipsis if shortened; a view that needs a short line has to shorten it itself), `"checks fail; nobody is assigned"` for a pull request in an unwatched repository with failing checks, and `null` for any other pull request. `needs` is present on every item, including in `snoozed`: always `null` for pull requests, and `null` everywhere when none of `decision_tag`, `parked_tag` and `confirm_tag` is configured in `work.toml`. When at least one of those keys is configured, `task` and `wait` items carry `"parked"` if the task has `parked_tag`, else `"decision"` if it has `decision_tag`, else `"confirm"` if it has `confirm_tag`, else `"action"`. A changed tag appears after the next poll or `waiting collect`. A task whose link is a pull request already in the list is left out.

Every item of kind `task`, in `items` and in `snoozed`, also has `pull_state`: the state in the [pull request list](#pull-request-list) of the pull request its `url` names, or `null` when it has no url or the list holds no row for it, as for a task's `link` under [owners](#owners).

Every pull request item, in `items` and in `snoozed`, that a bot opened also has `bot` with the bot's login, for example `"bot": "dependabot"`; the field is left out when a person opened the pull request or GitHub names no author (a deleted account). A bot is what GitHub calls one: the author's GraphQL type is `Bot`, whatever its name. A bot's pull request that somebody else pushed to is still the bot's. The poll learns the login from the search for review requests and keeps it in `waiting.json`, under a top-level `bots` key an older build reads and ignores, from round to round — also while only the pull request list holds the item — so the field does not appear and disappear. A round that may not have read the whole list leaves what it learned, and the entry leaves with the item.

An item of kind `task`, in `items` and in `snoozed`, whose text holds a push command for the maintainer also has [`pushes`](#pushes).

The names are optional. Put them in `waiting.toml` beside `poll.toml` (write it by hand or [install it from the definitions repository](#installing-clock-rules)). Without it there are no `wait` items. A name matches as a whole word, in any case:

```toml
maintainer_names = ["Ada", "the maintainer"]
```

`slimemold poll --apply` collects the list on every round, and `slimemold waiting collect` rebuilds it on demand; both need the poll's GitHub tokens. Each round sends one search per distinct token (one, unless repositories have tokens of their own), reads the task command of `work.toml` beside `poll.toml`, and stores the result as `waiting.json` in the clock state directory. `work` and the digest only read that file. A pull request leaves the list once the maintainer has reviewed it or it was closed, and a task once it is done or lost the tag, or, with [`push_tag`](#pushes), once all its pushes are done. The first-seen time goes with the item.

To rebuild the list at once instead of waiting for the next poll:

```sh
slimemold waiting refresh
slimemold waiting collect
```

`slimemold waiting refresh` takes `--as-clock`, `--config` and `--state-dir`, needs no GitHub token, writes a request file into `waiting-requests` (mode `0700`) in the clock state directory and waits for a collection that started after the call. It prints one JSON object with `event: "waiting-refresh"` within 30 seconds:

- `status: "refreshed"` (exit `0`), with `refreshed_at` (UTC, `Z`), `complete` and `problems` as in `work --json`. A failed GitHub read still returns `refreshed` with `complete: false` and the reason in `problems` as long as `waiting.json` was written.
- `status: "pending"` (exit `1`) with `reason: "not-picked-up"` (no service took the request within 12 seconds) or `"still-running"`.
- `status: "refused"` (exit `1`) with `reason: "not-configured"` when the poll is off.
- `status: "error"` (exit `1`) with `error`. Wrong arguments exit `2`.

`slimemold waiting collect` takes the same flags, needs the same GitHub tokens in its environment as `slimemold poll`, and prints one JSON object (`event: "waiting-collect"`). It runs one collector at a time (sharing `waiting-collect.lock`), clears `waiting-requests` before starting, reads the review-request search, the task command and each watched repository that currently has a pull request on the list (in parallel, a few at a time), leaves `pulls.json`, `poll.json` and every other poll state untouched, sends nothing to anyone, and ends snoozes by the poll's rules. Where a watched repository was just read directly, that reading overrides a lagging search index and an older row in `pulls.json` (and an overlapping poll that read the repository earlier will not bring the removed row back). Someone with tokens in their shell can run `waiting collect` directly.

The [built-in clock service](clock-service.md) (`slimemold clock run`, configured via `[jobs.waiting]` in `clock-service.toml`) supervises `waiting serve` automatically alongside `tick`, `poll`, and `resources`. For callers without GitHub tokens when running without the clock service, run `slimemold waiting serve -- <command> [args...]` under a service manager. It takes the same flags as `waiting refresh` and checks the same request folder about once a second. Only a fresh request starts the command. Use a wrapper that loads the tokens and runs `slimemold waiting collect` for the same config and state. Pass the collector flags to the wrapper after `--`.

With `--as-clock`, the wrapper receives only `HOME`, `LANG` and the system's default `PATH`. Without that flag it receives a small set of ordinary environment variables, and in both modes the wrapper supplies the GitHub tokens. Use absolute paths in the wrapper, have it set any variables it needs, and write diagnostics to its own log when needed.

Each run has closed stdin and a 40-second limit. The service discards the command's output and prints one JSON record with the result and duration. If the command fails and a fresh request remains, the service tries again after about five seconds. Start the service through the stable path to the installed `slimemold`. When that path points to a new installation, the service finishes any active run and exits successfully so the service manager can start the new build.

In a launchd agent plist:

```xml
<key>Label</key><string>org.example.waiting-serve</string>
<key>KeepAlive</key><true/>
<key>ProgramArguments</key>
<array>
  <string>/usr/local/bin/slimemold</string>
  <string>waiting</string><string>serve</string><string>--as-clock</string>
  <string>--</string><string>/usr/local/bin/with-github-tokens</string>
  <string>/usr/local/bin/slimemold</string>
  <string>waiting</string><string>collect</string><string>--as-clock</string>
</array>
```

In a systemd user unit:

```ini
[Service]
ExecStart=/usr/local/bin/slimemold waiting serve --as-clock -- /usr/local/bin/with-github-tokens /usr/local/bin/slimemold waiting collect --as-clock
Restart=always
RestartSec=1s
KillMode=mixed

[Install]
WantedBy=default.target
```

`complete` is `false`, with the reason in `problems`, when the list may lack something: the search failed, was answered in part or found more than its 100 oldest; the task list, the names, the pull request list or the snoozed list could not be read; a repository of `poll.toml` is missing from the pull request list, or was not read in full within 20 minutes; the last successful read is more than 20 minutes old; nothing has been collected yet; or the poll is off. A failed read keeps what the last one found; where one of several tokens fails, the list holds what the others returned. An empty list with `complete` `false` does not mean that nothing waits.

An item can be put off until an RFC 3339 time (with an offset or `Z`, at most 7 days ahead) and brought back earlier:

```sh
slimemold waiting snooze owner/project#12 --until 2026-12-26T08:00:00Z
slimemold waiting unsnooze owner/project#12
```

Both commands accept `--as-clock`, `--config` and `--state-dir`, share `waiting.lock` with the poll (with a bounded wait), and print one JSON object on stdout with `event` (`waiting-snooze` or `waiting-unsnooze`), `status`, `key` (as the list spells it; pull request keys match without regard to case), and for a snooze `until` and `snoozed_at` in UTC ending in `Z`. `snooze` exits `0` with `status: "snoozed"` (also when replacing an earlier time), `1` with `status: "refused"` and `reason` (`unknown-key`, `until-past`, `until-too-far`, `list-unavailable`), `1` with `status: "error"` and `error` when the snooze file cannot be read or written, and `2` on wrong arguments (including a time without an offset). `unsnooze` exits `0` with `status: "unsnoozed"` or `"not-snoozed"`, `1` on `error`, and `2` on wrong arguments.

Snoozes are stored in `waiting-snoozes.json` in the clock state directory, apart from `waiting.json`. Active snoozes move from `items` into `snoozed` (each entry carrying the item's fields plus `until` and `snoozed_at`), after tasks linked to a listed pull request have already been hidden. A snooze ends by itself when `until` has passed, when the item's `since` or `reason` has changed, or when the item has left the list. Builds before the 1,000-character limit stored the hold reason cut to 200 characters; such a snooze goes on until the part it holds changes. After going back to one of them, a snooze on a longer reason may end once. Changes and departures are judged only on parts that were read in full, so a failed or cut read never ends a snooze. `slimemold poll --apply` clears ended snoozes from `waiting-snoozes.json`, while `work` and the digest only judge and never write. Each snooze, undo and automatic end (`expired`, `changed`, `left`) is recorded in run history. If `waiting-snoozes.json` cannot be read, `work --json` keeps all items in `items`, leaves `snoozed` empty, adds a problem and sets `complete` to `false`. Damaged JSON is treated as empty by `snooze`, `unsnooze` and the poll and replaced on the next write; a newer version or an unopenable file is left untouched and returns `error`. The file holds at most 1 MiB. A snooze that no longer fits returns `error` and leaves it as it was: bring back a snoozed item first.

### Pushes

Some branches only the maintainer can push, for example one that changes workflow files when the agents' token may not. Write the command into the text of a task with `maintainer_tag`, alone on its line:

```text
git -C ~/clones/project push git@github.com:owner/project.git 0123456789abcdef0123456789abcdef01234567:refs/heads/fix/ci
```

With `text_command` in the [task source](#task-source), the task's item then carries it as data. Without that key, or when the text names no push, the item has no `pushes`.

```json
"pushes": [
  {"repository": "owner/project", "branch": "fix/ci",
   "commit": "0123456789abcdef0123456789abcdef01234567",
   "command": "git -C ~/clones/project push git@github.com:owner/project.git 0123456789abcdef0123456789abcdef01234567:refs/heads/fix/ci",
   "subjects": ["chore: test on two systems"],
   "files": [{"path": ".github/workflows/ci.yml", "added": 12, "removed": 3}]}]
```

`text_command` runs with the task's key as its last argument, closed stdin, only `PATH`, `HOME` and `LANG`, two seconds and at most 1 MiB of output, which is the task's text in UTF-8. It runs only for tasks with `maintainer_tag` and a key such as `P-12`, and again for the same task only when its `updated` has changed; a task without `updated` is read every round. A text that cannot be read gives no `pushes`, is tried again the next round and does not make the list incomplete.

A task text is not trusted. Only a line that is exactly this command counts, and `command` is built again from its parts:

- The clone is an absolute path or starts with `~/`. Paths, names and branches consist of letters, digits, `.`, `_`, `-` and `/`; a clone path may also have `+`. `..` is refused, and so is a part that could be read as an option.
- The commit is written in full, and the target is a branch under `refs/heads/`. A forced push, any other option, and the all-zero commit, which would delete the branch, are refused.
- The branch is not the repository's default branch. The poll knows it for the repositories in `poll.toml`. While it is unknown, as for any other repository, the push is left out.

The same command twice in a task is one entry, and a task has at most 20.

`subjects`, newest first, and `files` compare the commit with the merge base of `origin`'s default branch in the clone, as last fetched there. Git runs there without network, tokens, hooks or any program the clone's configuration names. `added` and `removed` are `null` for a binary file. At most 20 subjects and 100 files are listed; `"cut": true` on the entry says that there are more. Both lists are `null` when the clone or the commit is missing, the clone's `origin` is another repository or the time ran out. Every round checks this again.

An entry leaves the list, and does not come back, as soon as one of these is seen:

- The branch on GitHub is at exactly the commit of the entry. Every round of `poll --apply` and every `waiting refresh` or `waiting collect` asks for the branches that are still open, in one query per token for every 100 branches, and spends at most about four seconds on it. If the branch is missing or at another commit, or the answer cannot be read, the entry stays; neither makes the list incomplete. What happens to the branch afterwards does not matter.
- The [pull request list](#pull-request-list) has a pull request of that repository with that commit as its head.

When a pushed branch is seen before the pull request list has a pull request for it, the task's owner gets one Callboard message for that push: which branch of which repository is there, at which commit and for which task, and to open the pull request and then update the task. A task without an owner that is an agent name goes to `answer_fallback`; without that key the message waits until the task has such an owner. Until the first try the message follows the task: a new owner gets it, and it is dropped when the task no longer asks for that push. Only `poll --apply --as-clock` sends, to agents on the [recipient list](#the-recipient-list). A push that a refresh took off the list is announced by the next such round, unless its pull request is listed by then. A message that got no reply is looked up in the conversation before it is sent again.

The item itself stays, because Slime Mold cannot tell whether the text asks for something else as well. Give a task that asks for nothing else the tag named by `push_tag`. Its item then leaves the list once every push is done. It stays while the text cannot be read, while a line looks like a push but is not exactly the command above, when the text names more than 20 pushes, and when the task also has `decision_tag` or `confirm_tag`. A push that is left out of `pushes`, because it targets the default branch or the default branch is unknown, still counts, so the item stays then too.

Reading the texts and clones takes at most about five seconds of a round. What does not fit follows in the next one. `waiting.json` keeps the pushes under a top-level `pushes` key. `waiting-pushed.json` remembers which are done and who was told, for as long as the task asks the maintainer and at least 90 days. Older builds ignore that file, so going back and forward again sends no second message. Before going back, remove `push_tag` from `work.toml`: an older build refuses a key it does not know. Pushes that would make `waiting.json` too large to read are left out.

The maintainer's shell runs `command` with the hooks and configuration of the clone it names, so check that path before running it.

### Answering a trial

An answer records only whether something worked and never grants approval. On a waiting task with `needs: "confirm"`, `asked_by` names the agent who requested the trial and `detail` describes what to try. The list includes each field when available, also in `snoozed`. The requester must be an agent name. The detail is plain text with whitespace collapsed and at most 1,000 characters, including an ellipsis if shortened. When `detail_field` and `hold_field` name the same field, the text is in `reason` and `detail` is left out.

```sh
slimemold waiting answer P-12 --confirm
slimemold waiting answer P-13 --error < feedback.txt
```

The command accepts the same `--as-clock`, `--config` and `--state-dir` options as `waiting snooze`. Give it up to 4,096 bytes of UTF-8 on stdin. An empty stream or a terminal gives an empty string. Slime Mold keeps the text out of arguments, output, logs, messages and run history.

The command prints one JSON object with `event: "waiting-answer"`, `key`, `at` in Unix seconds and `status`.

- Exit 0 with `"answered"` includes the answer `id` and `outcome`. The item disappears from both lists immediately. The next task read replaces the stored list. A read that started before the answer finished cannot restore the item. Mark the task again for a new trial.
- Exit 1 with `"refused"` includes a `reason` and runs no writer. The reasons are `unknown-key`, `not-confirm`, `list-unavailable`, `no-answer-command`, `text-too-long` and `invalid-utf8`.
- Exit 1 with `"error"` includes an `error` of `stdin-unreadable`, `answer-state-unavailable`, `answer-command-unavailable`, `answer-command-failed` or `answer-command-timeout`. The three writer errors also include the answer `id`. Exit 2 indicates incorrect arguments.

These are five separate replies, in order for a confirmation, an error with a message still due, an error with no recipient, a refused repeat and a failed writer.

```jsonl
{"event": "waiting-answer", "status": "answered", "key": "P-1", "id": "1678773bdd49422ca21a0ec623b5ccfe", "outcome": "confirm", "at": 1798436039}
{"event": "waiting-answer", "status": "answered", "key": "P-4", "id": "7ad116f39b7d45139697847121105c0a", "outcome": "error", "notification": "pending", "at": 1798436042}
{"event": "waiting-answer", "status": "answered", "key": "P-5", "id": "6b3e415cc6134c6aace0b5b34c7ee2c2", "outcome": "error", "notification": "no-recipient", "at": 1798436042}
{"event": "waiting-answer", "status": "refused", "key": "P-3", "reason": "unknown-key", "at": 1798436042}
{"event": "waiting-answer", "status": "error", "key": "P-3", "error": "answer-command-failed", "id": "25b77fb65d1f48b3a76f6b5c7e718c83", "at": 1798436041}
```

Slime Mold serializes answers with `waiting-answers.lock`. If a second answer waits five seconds for the lock, it exits 1 with `status: "error"` and `error: "answer-state-unavailable"`. Repeat it once the first call finishes. Slime Mold holds `waiting.lock` while checking the list and saving the answer in the private `waiting-answers.json` in the clock state directory, then releases it during `answer_command`. It takes the lock again to record the result. Poll and snooze can run during the write. The writer runs directly with only `PATH`, `HOME` and `LANG`, has 30 seconds and receives one JSON object on stdin. At the deadline Slime Mold sends `SIGKILL` to the writer’s process group. Its stdout and stderr are discarded.

```json
{"schema_version": 1, "id": "358e39ea15c74ef092b588339c7b472d", "key": "P-13",
 "outcome": "error", "at": "2026-12-26T08:00:00Z", "text": "The window stayed closed.",
 "asked_by": "lead-a"}
```

The writer must record the outcome and text in the task, then close it on `confirm` or remove the waiting and trial tags and hand it to `asked_by` on `error`. Both outcomes must take the task off the waiting list. The error payload uses `answer_fallback` when the task names nobody, or `null` when neither is available. The writer must handle that case according to the task source's routing rules. The confirm payload omits `asked_by`. Exit 0 only after all changes are durable. Record the ID with the changes and return 0 without repeating them for an ID already written.

After failure or timeout, the item stays available and Slime Mold keeps the text. Repeat the same outcome and text to reuse the ID and timestamp. Changing either replaces the unfinished answer with a new ID and timestamp and drops the old text. Slime Mold deletes the saved text on success.

The first write may have succeeded before its reply was lost. If the writer receives a new ID for the same task, it must record the later answer too and leave the task in the state required by that answer, even if the earlier answer closed it.

An error also requests one ordinary Callboard direct message with the key and outcome, which can wake a stopped agent. Only agents on the [recipient list](#the-recipient-list) may receive it. A failed send still gives exit 0 and `"answered"`. The `notification` field has these values.

- `sent` means Callboard stored the message.
- `no-recipient` means neither the task nor the fallback named anyone.
- `pending` means delivery failed or could not be confirmed.
- `recipient-removed` means the agent is outside the permitted list.
- `paused` or `restart-window` means the clock is paused or the agent is near a scheduled restart.
- `provider-out` or `provider-record-unreadable` means the agent is waiting for its provider or the provider record could not be read.
- `sender-changed` means a retry needs the original sender to check its conversation.

`poll --apply` retries deferred messages, searching the original sender’s conversation for the answer ID after an uncertain send. If the answer lock is busy, the next poll tries again. Use `--as-clock` for both commands when running as the clock.

Before going back to a build without trial answers, finish any pending writes and remove `confirm_tag`, `asked_by_field`, `detail_field`, `answer_command` and `answer_fallback` from `work.toml`. The older build also needs a fresh waiting list without `"confirm"` or its fields. It ignores `waiting-answers.json`.

## At the terminal

Commands for the person looking after the fleet.

```sh
slimemold sessions          # configured agents, dispatched spores, and other local sessions
slimemold sessions --json   # the same as one JSON document
slimemold sessions --recorded --json  # every session whose ID Slime Mold recorded, ended ones included
slimemold attach lead-a     # attach to that session's tmux session, starting the agent first if it is not running
slimemold attach lead-a --fork  # attach to a copy of it, and leave the agent to its work
slimemold attach lead-a --side --topic "backups"  # open a fresh side session beside it
slimemold attach            # pick one from a list that narrows as you type
slimemold waiting refresh  # ask for a fresh waiting list and wait for the result
slimemold waiting collect  # rebuild the waiting list from GitHub and the task source
slimemold waiting snooze owner/project#12 --until 2026-12-26T08:00:00Z  # put off a waiting item
slimemold waiting unsnooze owner/project#12  # bring back a snoozed waiting item
slimemold waiting answer P-12 --confirm  # record a successful trial
```

`sessions` lists every configured agent in name order, then the other live sessions it can verify on this machine. A managed agent's session is the one Bellhop has bound to its name. What it is doing comes from [hooklinesinker](https://github.com/nielsmadan/hooklinesinker), which must be on `PATH` (`hooklinesinker sessions --json`, protocol 1), matched on the harness and the session ID together. A report that names a tmux pane counts only when it is the bound pane on the bound tmux server; when no single report is left, the state is `unknown`.

An unmanaged row requires a running local report and a matching process ID and start time, with no overlapping live Bellhop conversation, process or pane. It uses the unique local Callboard handle if available, otherwise the reported tmux session name or conversation ID. A session can be listed without being attachable, including one running outside tmux. Local sessions opened over SSH count; remote machines, stale process reports and sessions the reporter does not know about are not included.

A dispatched worker appears as `spore` under its `project/task` when one verified dispatch matches the reported harness, native session ID, and the live process it pins: the pinned harness process for a Codex, Pi or Claude worker, or the native session and its process recorded when a configured Antigravity worker's startup check settled. Without a unique match, the row keeps its unmanaged name and kind. The task label is for `sessions` and does not change attach names or which agents the cycle can stop or start.

| `state` | Meaning |
|---|---|
| `working`, `idle` and the other phases hooklinesinker reports | the bound session's latest phase, with a problem from its last failed turn in parentheses |
| `not running` | Bellhop's bindings were read and none is live for the agent |
| `unknown` | the bindings could not be read, or a session is bound and nothing certain is reported for it |

The other columns are how long ago that state was seen, how full the context is where the harness reports it, whether the session can be attached to (`yes`, blank, or `?` when tmux could not be asked), and the conversation's title. A session can be attached to when the tmux pane Bellhop recorded for it still exists in the tmux session it recorded, on the tmux server it recorded, and the process Bellhop bound is still running inside that pane with the start time it recorded. A tmux session that merely has the agent's name does not count, and neither does one recreated under the same name or on a restarted server. A window linked into a second tmux session is still found under the session Bellhop recorded. When any of this cannot be checked (tmux did not answer, the binding names no full route, the bound process is not found), the column shows `?`.

The JSON document has `schema_version` 1, a `sessions` list with the same fields unformatted, and `problems`: whatever kept part of the picture from being read. `managed` is true only for configured agent rows, `task` is the verified `project/task` for a spore or null, `side_of` is the configured agent's name for a side session or null, `fork_of` is the configured agent's name for a fork or null, `attachable` is true, false or null, and `tmux` holds the recorded socket, session and pane (`kind` is shown in the table only). A problem does not fail the command; the rows show what is known and say `unknown` for the rest. Problems go to stderr in the plain form. The Bellhop, Callboard, and dispatch stores are read without changing their databases or sidecars.

`attach NAME` replaces itself with `tmux -S <socket> attach-session -t <session ID>` for the verified session. An exact configured agent name uses its Bellhop binding and does not wait for hooklinesinker. A configured agent whose live session has no verified tmux session is refused, even if a Callboard handle has the same name. A configured agent with no live session is started first, as described under [starting an agent to attach to it](#starting-an-agent-to-attach-to-it).

A project name works wherever a name goes, `--fork` and `--side` included: the `[recipients]` table of `tasks.toml` beside the sync config (the file of [waiting tasks](#waiting-tasks)) maps project names to the agents that look after them, so with `widgets` sent to `lead-a` there, `attach widgets` does everything `attach lead-a` does. Routing reads that file whole: it works only when `tasks.toml` is complete as the waiting-tasks file, and having it there also switches the waiting-tasks round on. An exact configured agent name always wins over a project name, and a session the command can attach to right now wins over a project of the same name. When a project name was used, `attach` says in one line on standard error which agent it means. A project whose agent is not configured fails with that agent's name. Where there is no `tasks.toml` beside the sync config, names work exactly as above, and a name that fits nothing is answered with up to three agent names closest to it; where a `tasks.toml` is there but cannot be read, such a name additionally says the project routing could not be read; where it can be read, the closest names are chosen from agents and projects alike.

For an unmanaged session, give its exact local Callboard handle, not its tmux name. The handle must be joined to one live session reported by hooklinesinker, and the reported process and its start time must match the pane on the reported tmux socket. A session reached via SSH can still be local: its reported process host and SSH destination must both match this machine. If the handle is left over and nothing running is reported for it, attach says that no session has the name. Attach rechecks the conversation, the pane, the handle's route and Bellhop's bindings, and refuses a changed or shared route or an overlapping binding. Messages and changes to other handles or bindings during the check do not stop it. These checks and the attach are separate observations. The lookup for an unmanaged session does not run Bellhop or Callboard commands, start a session, or rebind one; only a configured agent with no live session is ever started.

If Callboard has a nonempty write-ahead log, attach reads a private snapshot with a 256 MiB limit on the database and log together. If they exceed the limit, use tmux directly. Without a nonempty log, it can read the roster without copying the database.

Without a name it needs a terminal, lists verified attachable sessions under their existing local or agent names, then the configured agents that are `not running`, and takes your choice. This also works for an unmanaged session that has no Callboard handle. It shows any discovery problems before the choice. Attach refuses to choose between multiple running conversations reported for one unmanaged process. The choice is verified again after you choose; a changed conversation, process or tmux session is refused rather than substituted.

On a terminal (standard input and output both terminals, `TERM` set and not `dumb`) the choice is a picker on its own screen: a line to type in and the list below it with the same columns as `sessions`. The list holds the configured agents (the running ones to attach to and the ones that are not running, to start) and any running [side sessions](#opening-a-fresh-side-session-of-an-agent) and [forks](#attaching-to-a-copy-of-an-agent) of configured agents. Any other session (a dispatched worker, someone's own session) is left out; `attach NAME` still reaches it and so does the numbered menu. A configured agent that is not running carries `[start]` in front of its row and `start` in the `TMUX` column. Typing narrows the list by session name, ignoring case, in this order: the exact name, names that start with what you typed, names that contain it, then names that contain its characters in order; rows of the same rank stay in list order. Up and Down (or Ctrl-P and Ctrl-N) move the highlight, PageUp, PageDown, Home and End move further, Backspace deletes a character and Ctrl-U clears the line. Enter chooses and Esc or Ctrl-C leaves without attaching to or starting anything (exit code 1). When the list is longer than the window it scrolls, and the last line says which rows show. The picker clears its screen when it ends and restores the terminal's settings on every way out, including `SIGTERM` and `SIGHUP`.

What follows a choice is the same as for the numbered menu: attach to a running session, or for an agent that is not running ask `Start it and attach? [y/N]`; anything but `y` or `yes` starts nothing. When standard output is not a terminal, or `TERM` is `dumb` or unset, the numbered menu is used instead (standard input must still be a terminal; otherwise attach says to name a session or run it in a terminal, as before): the same list, every row it offers, including the other sessions, one numbered line each, and you type the number. If choices share a name, the list adds a `CONVERSATION` column with their IDs.

### Sessions Slime Mold started

`slimemold sessions --recorded --json` lists every harness session that Slime Mold started and whose ID it recorded, running or ended, for a tool that archives or deletes old sessions and must leave everybody else's alone. It changes nothing, takes no `--config`, reads no transcript and opens no file in a harness home. The dispatch store is read from a private copy, so the command takes no lock the clock could wait for.

```json
{"schema_version": 1,
 "sessions": [{"harness": "claude", "session_id": "…", "home": "/srv/homes/claude", "agent": "lead-a", "spore": null,
               "kind": "agent", "running": false, "ended_at": "2026-01-01T08:00:00Z", "resume": false}],
 "problems": []}
```

| Field | Meaning |
|---|---|
| `harness` | `claude`, `codex`, `pi` or `antigravity` |
| `session_id` | the native session ID as Slime Mold recorded it |
| `home` | the harness home the session was started with, or `null` when it was not recorded; do not assume the harness's default home |
| `agent`, `spore` | for a permanent agent, side session or fork, `agent` is the agent it belongs to and `spore` is `null`; for a worker, `agent` is `null` and `spore` holds `attempt`, `project`, `task` and `outcome` |
| `kind` | `agent`, `spore`, `side` or `fork`, so a reader can tell side sessions and forks from an agent's own sessions |
| `spore.outcome` | `accepted` or `dropped` once the lead recorded that decision, otherwise `open`, also for a worker that was retired without either |
| `running` | `true` when a process recorded for the session is alive or hooklinesinker reports the session as running, `false` when both were read and neither says so, otherwise `null` |
| `ended_at` | when Slime Mold recorded that the session's process had ended (UTC, RFC 3339), or for a permanent Antigravity session, side session or fork when the clock observed that its process and pane were gone; `null` when there is no such record, and whenever `running` is not `false` |
| `resume` | whether the agent's next start would reopen this session. Always `false`: Bellhop and the launcher open a new session at every start |

A session is listed only under an ID that Slime Mold stored itself: in the launch record its adapter writes (for a permanent Codex agent, the first thread ID from its verified Bellhop binding), in the dispatch store, or in its attached-session record (`attached-sessions/` in the clock state directory) for a side session or fork. Claude and Pi side sessions receive a generated `--session-id` at start; Codex side sessions record their ID once hooklinesinker proves it for the verified pane and process; forks record their own new session ID from the receipt and refuse a receipt that repeats the original's ID. Nothing is inferred from a folder, a time, a session name, an unverified Bellhop binding or a harness's own session list. A second conversation opened in the same process is not listed. Side sessions and forks opened before this state existed are included when their session ID and owning agent can be proved while they run (or from `fork-starts/` metadata), and otherwise named in `problems`. An ID recorded for two owners (including an agent and a side session or fork) or with two homes, a record that cannot be read, and every session named by a worker's record that does not match its attempt (another launch, session or process) are left out and named in `problems`.

`ended_at` comes from a launch record's end or from an exit that `spore retire`, or `spore close` for Antigravity, verified and stored with its time. For Claude, Codex, Pi permanent agents and dispatched workers, a process that is merely gone, a finished task and a merged pull request are not ends, so a session cut off by a crash or a restart of the machine keeps `null`. For a permanent Antigravity session, a side session or a fork, where `exec` leaves no wrapper process behind to write the exit, `clock-nudge` records the time of the first look that finds its process and pane gone (`ended_at_observed: true`), so `ended_at` reflects observation time rather than exact exit time; if the clock was off while a session ended, it receives the time of the first look after the clock returns. Transient side-session files in `side-sessions/` are still pruned once the pane is gone, while `attached-sessions/` records outlive the pane and are pruned on the same 30-day retention as `launches/`. An older build ignores `attached-sessions/` and leaves the folder as it is. `ended_at` is also `null` unless `running` is `false`, because somebody may have resumed the session elsewhere. It says when Slime Mold's own process ended (or was seen gone): if somebody resumed the session after that and closed it again, nothing here shows it.

**`running: false` and `ended_at` do not prove that nobody has the session open.** They say that no recorded process is alive and that hooklinesinker, asked last, does not list the session. hooklinesinker can miss an open one: it drops the record of a Codex app-server session after 24 hours without an event, its records may have been reset, or the harness home may lack its hooks. For the first case, all Codex sessions not seen alive get `null` while a live Codex process is in neither Slime Mold's records nor hooklinesinker's list, and `problems` says so. A session that somebody opened inside a process that is accounted for, such as another agent's Codex server, still goes unnoticed. Before deleting a session, run the command again and also check for recent activity in the session itself.

`problems` also holds what made `running` uncertain. Any problem hooklinesinker reports, which can be up to ten minutes old and come from another session, leaves `running` and so `ended_at` at `null` for every session not seen alive. One line then says so, which tells that apart from sessions that have not ended; run the command again later. When `problems` is not empty, the list may be short, and a launch whose record is damaged is missing from its session's row, so the row may show the end of an earlier launch. The command exits 0 either way. These sessions are missing:

- **Permanent agents', side and fork sessions that ended more than 30 days ago**, because their launch and attached-session records are [removed](#run-history). A worker stays listed from the dispatch store, which is not pruned; without its launch record it loses `home` (except for Antigravity) and, unless a retirement or an Antigravity close stored the time, `ended_at`.
- **Permanent agents' sessions without a launch record**: those from before Slime Mold kept such records, those started without its [adapters](#self-exit-on-macos) or launch metadata, and those whose record could not be written. Nothing in `problems` tells you about these.
- **A permanent Codex agent's session before its first verified live Bellhop binding.** If the agent calls [`slimemold.exit`](#self-exit-on-macos) first, its adapter can record the verified thread ID at exit. Earlier launches may have no ID and remain missing. `problems` counts these launches.
- **A worker for which no session ID was stored**: Codex until its startup is verified, Antigravity until its original session is recorded, and Claude or Pi when its processes were never recorded with the attempt and its launch record is gone. `problems` counts these too.

`home` is recorded at launch, when the harness's home variable (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `PI_CODING_AGENT_DIR` or `ANTIGRAVITY_HOME`) is set to an absolute path without `..`. Launch records written before this command was added lack it.

### Starting an agent to attach to it

Agents that run only while they have work are usually not running when you want to talk to one. `attach NAME` for a configured agent with no live Bellhop binding starts it and then attaches. It says so in one line first:

```text
slimemold attach: lead-a is not running; starting it and attaching once it is ready (up to 150 seconds)
```

The start goes the way the clock starts an agent for a scheduled `launch`: the same `bellhop launch` call as the clock (`--from slimemold-clock`, waiting for the session to be ready), so the fleet launcher behind Bellhop runs its start check and writes its launch records as for any clock launch. It can start any agent of the clock's own sync config (`~/.config/slimemold/config.toml`), on the [recipient list](#the-recipient-list) or not: that list limits whom the clock contacts and starts by itself, and here a person asks. Bellhop records the cause `attach` followed by eight hexadecimal digits of the run; nothing else marks the session, which is an ordinary session to `sessions`, the restart logic and the leftover-session checks. The session's first prompt is:

```text
Operator attaching. The operator is attaching to this session from a terminal to talk to you. Carry on with what you are doing; if you have nothing in flight, wait for the operator's message and do not end your session in the meantime. Consult your standing instructions. No task is assigned by this notification.
```

After the request it looks every second for the agent's session in Bellhop's store and its tmux pane, verified as above, and attaches once it is there. The 150 seconds are one deadline fixed just before the request, Bellhop's own wait for the session to be ready included. Before every single read (Bellhop's store, tmux, the process list) the time left is worked out again and is that read's limit; a read for which no time is left is not made. So the last read starts before the deadline, and no result arriving after it is used: such a session is neither attached to nor recorded as running. Once the pane is verified, nothing more is asked of Bellhop; only the run-history row is written (waiting at most five seconds for a busy store) before attach replaces itself with tmux. An agent that Bellhop shows running by then, because someone else started it meanwhile, is attached to without a second start. If something else starts the agent in the moment between attach's last look and its request, Bellhop starts no second session and hands the prompt above to the session that is running as an ordinary message; the prompt is written to be true for it too.

**When it refuses.** Nothing is started, and the line says why and what to do, when:

- standard input is not a terminal, or `attach` runs inside an agent's session (through any wrapper), or who is calling cannot be established: the same checks as [`cycle start`](#starting-the-fleet-again). They catch an agent's mistake; they are no barrier against a process on the same account, which can give itself a terminal or detach from its parents, and they give it nothing it could not do with Bellhop directly;
- starts are paused, or the pause cannot be checked;
- the [recipient list](#the-recipient-list) is damaged, or the administrator’s policy has no list and `recipients.toml` is missing;
- the agent is not in the clock's own sync config (`attach --config` can name one that is not), or that config names another Bellhop;
- the shell reads Bellhop's sessions from another place than the one the clock starts agents through (a different `HOME` or `XDG_STATE_HOME`), since attach would then start the agent in one and wait for it in the other;
- a `cycle` command, another `attach` start or a [`restart`](#restarting-an-agent-now) is running (they share one lock, held for the whole run), or the clock is starting the fleet after [a shutdown on request](#the-start-after-a-shutdown-on-request);
- the agent is not running and [waits for its provider](#when-a-provider-runs-out), or it cannot be read whether it does;
- the clock has a `launch` or `restart` of the agent due now (within five minutes of its time) or a restart of it in its recovery time: let the clock start it, or try again once it has run. This does not hold for an agent the clock may not start, one missing from the [recipient list](#the-recipient-list) or the administrator’s;
- an interrupted [`slimemold restart`](#restarting-an-agent-now) of the agent is not finished: the clock goes on with it, or run that command again;
- an earlier restart of the agent is still on record and its old session is not confirmed gone, the same test by which the clock holds its own start; a record whose old session has gone does not hold the start;
- Bellhop's binding for the agent is unclear (still `starting`, `failed` in a way that may have left something behind, live but not reachable) or Bellhop cannot be asked: check it as [an agent that stays unclear](#starting-the-fleet-again) describes. A binding whose earlier start failed before the session was ready, or whose session has plainly exited, is started.

**An agent only you start.** Give its manifest no `restart`, `keepalive` or `wake`, and leave its name off the [recipient list](#the-recipient-list), out of the nudge `members` and the routing files. The clock then neither starts nor contacts it (including in [a shutdown on request](#a-shutdown-on-request)), and `cycle start` leaves it out. When you run `cycle shutdown` yourself, it asks its running session to save and exit and waits for it, and `--force` and `--force-unseen` treat it by the same rules as any other asked session. This does not stop others: a Callboard direct message or `bellhop send --wake` still starts any agent in Bellhop's config that is not running, unless it [waits for its provider](#when-a-provider-runs-out).

When Bellhop gives no clear reply to the request (it timed out, or printed something that is not its answer), a line says so and the wait goes on.

A refused start writes nothing. Each start writes `attach-start` events to the run history, with the agent as `target` and the Bellhop `cause`, where `slimemold log` shows them: `requested` just before the request, then, from the same read of Bellhop's store that verified the pane attach goes to, `running` (class `ok`) when that binding's cause is attach's own request, or `found-running` (also `ok`) when it is not known to be: with the binding's cause as `found_cause`, which `slimemold log` shows beside attach's own `cause`, or without one when the store records no cause, `failed` with Bellhop's reason, `timed-out` with what kept it (both `error`), or `interrupted` (`skipped`).

| Exit status | Meaning |
|---|---|
| 1 | as before: no such session, a live session that cannot be verified, or something could not be read; also a menu answered with anything but `y`, or left with Ctrl-C or end of input, which starts nothing |
| 2 | refused; nothing was started |
| 3 | the start failed: Bellhop or the launcher refused it (the launcher's own start check included) |
| 4 | the session did not become attachable within 150 seconds; it may still come up, so check `slimemold sessions` |
| 69 | the pause could not be checked, as `policy start-check` reports it |
| 75 | starts are paused, as `policy start-check` reports it |
| 130 | interrupted with Ctrl-C; the line says whether the start had been requested |

A start that was requested and then interrupted, timed out or was killed before the attach leaves a running session nobody is attached to. It behaves like any other session: `attach` attaches to it, the clock and the nudge treat it as they treat any session.

**While you are attached.** Of the things the clock does because a session is idle or due:

- the [nudge](#nudge) passes over a member whose tmux session has a client attached and nudges the next one in rotation; when every member has one, it sends nothing and records `attached`;
- a scheduled `launch` (`wake`, `keepalive`) leaves a running session alone anyway;
- a scheduled restart still asks the session to save and exit, so that a client left attached cannot hold off a restart; you see its notice arrive;
- the [idle-worker](#idle-workers) notice and the poll's other messages are deliveries like any other message;
- [`cycle shutdown`](#bringing-the-fleet-down) is asked for by a person and is not held.

A client counts as attached when tmux, on the socket Bellhop recorded, lists the bound pane in a tmux session with a client attached. When tmux cannot be asked, the session counts as not attached.

### Attaching to a copy of an agent

`attach NAME --fork` opens a copy of a configured Claude Code, Codex or Pi agent's conversation and attaches you to it, whatever state the agent is in:

- **Running, with a completed turn:** copies the live session up to its last completed turn, also while the agent is in the middle of a turn. If the agent is still running on a different supported harness than Bellhop's config currently names (for example after a nightly move), it copies that running session using the agent's engine definition for that harness.
- **Running, but its current session cannot be copied now** (no completed turn yet, still starting, running on Antigravity, HooklineSinker problems, the session ended or changed during the copy, over 128 MiB, or a damaged transcript): copies the agent's newest earlier ended session that can be copied. If a running session ends during the copy, that session itself becomes the newest ended one and is taken when it has a completed turn.
- **Not running (including an agent currently configured on Antigravity):** copies the agent's newest ended session on Claude Code, Codex or Pi that can be copied without starting the agent.

The agent notices nothing: its session, its transcript, its process and its Bellhop binding are left alone.

```text
slimemold attach: copying the conversation of lead-a
Fork lead-a-fork-1 of lead-a. The copy ends with the turn completed at 2026-12-20 09:30, 4 min ago.
```

When copying an earlier session, the command says why it did not take the live session, which earlier session it copied and when that session ended (and notes any skipped excluded or unsupported sessions). The line shown in tmux and the first message to the fork say the same, so the model knows a newer session of the original may exist:

```text
slimemold attach: lead-a has not completed a turn yet; copying its previous session, which ended at 2026-12-26 15:51
Fork lead-a-fork-2 of lead-a, from its previous session. The copy ends with the turn completed at 2026-12-26 15:51, 4 h ago.
```

The copy goes up to the last turn the session completed, and the second line, which tmux also shows for eight seconds, says when that was. The session has the agent's own prompt file, model and effort, and [the notice of a fork](#fork-a-session) after the prompt, with two more points: a person sits at this terminal and is to be asked directly, and the agent's workers, reminders and messages are not the fork's. The fork runs on the agent's tmux server in a session of its own, named `NAME-fork-<number>` (lowercase letters, digits and `-`, with the agent prefix capped at 24 characters and shared as the counter key, never colliding with tmux, records, configured agents or Callboard; numbers are reserved before copying and never reused, and a missing counter starts after the highest number seen across all four or refuses if Callboard's store cannot be read). `attach --fork` passes `--title=<name>` to `rl session fork-checkpoint` so the copied session carries the fork's name in every harness, falling back without `--title` on an older Ringleader that refuses it with exit 2 and `invalid_request`. When the agent is not running, the command uses the tmux server from Bellhop's kept `failed` binding row when a server runs there, or else the single running tmux server named by the other agents' live bindings; it never starts a tmux server. The temporary sealed copy is always deleted at the end, also after a refusal or Ctrl-C.

**Earlier and archived sessions.** Earlier sessions come from the launch records under `launches/` in the clock's state directory, newest first (deciding whether a launch has ended from its recorded process even when `ended_at` is missing; `codex-terminal` records and records without a session ID are skipped). At most 10 older sessions are tried (counting only sessions where a file is looked for; sessions skipped because their harness cannot be forked or has no engine in the agent's definition do not count against the 10-session limit). If an earlier session ran on a different harness than Bellhop's current entry, the fork runs on that session's harness with the model and effort from the agent's definition (`agent.toml` and `strengths.toml`); sessions on a harness that cannot be forked (such as Antigravity) or with no engine in the agent's definition are skipped and noted. For an ended session, the command looks for the transcript in the recorded harness home first (Claude: `<home>/projects/*/<session id>.jsonl`, single match; Codex and Pi: their session stores), verifies the file did not change during the copy (for a Codex parent rollout, it checks the copied prefix), and confirms from the recorded process and Bellhop's bindings that the session did not come back to life. Only when a transcript (or a Codex `history_base` parent rollout) is not in the home does it ask `rl session locate --source <harness> <id> --json` with that harness's home in the environment so archived sessions can be copied read-only without unarchiving (an older Ringleader without `session locate`, exiting 2, continues without archived sessions).

**How the harnesses differ.**
- **Claude Code:** model and effort come from the agent's entry in Bellhop's config (or its Claude engine definition for an earlier session), with provider `anthropic`. A background task or scheduled reminder stays with the agent, as tested with Claude Code 2.1.355.
- **Codex:** model and effort come from Bellhop's config (or its Codex engine definition for an earlier session; `persistent` is refused because it lets the fork work on by itself). The provider comes from `model_provider` in the session's `threads` row in `state_5.sqlite` (falling back to `session_meta.model_provider` for an archived ended session whose database row is gone, never from `config.toml` and never assumed to be `openai`); an unconfigured pair shows its error in the pane. A conversation split across rollout files after a turn was taken back is joined through `history_base` (across the home and Ringleader's archive when split by archiving). Because a Codex fork does not carry the original's `developer_instructions`, it gets its role from the prompt file in the fork notice, which stays across `/compact`.
- **Pi:** provider and model come from the agent's `provider/model` entry in Bellhop's config (or its Pi engine definition for an earlier session, split at the first `/`, so model IDs containing `/` stay intact), and the effort must be one of Pi's.

**Coming back.** While a fork of that agent opened this way still runs, the same command returns to it and says when it was made, also when the original is not running; `--fork --new` makes another one, and the command then returns to the newest that runs. `attach <its name>` also returns to any running fork by its tmux session name (including forks opened under earlier names before numbered naming), and bare `attach` lists running forks of configured agents in the picker. Closing the terminal leaves the fork running. When the harness exits, its pane and tmux session are gone. Nothing starts it again. A fork that gives up within three seconds (or a Pi fork whose resolved model does not match) counts as not started: its pane stays open and shows why, and the command names it and makes no further copy until you close that session or add `--new`. `sessions` lists running forks with kind `fork` and their name as title (replacing Codex's `Fork of <session ID>`), and neither the clock nor Bellhop takes a fork for the agent.

**You need** what [`fork start`](#fork-a-session) needs, the agent on Claude Code, Codex or Pi, started by Bellhop, `node` on the launcher's `PATH` for Pi (Ringleader needs it to check Pi), and [Ringleader](https://github.com/nielsmadan/ringleader), which writes the copy only for a harness version verified on this machine: after a harness or Ringleader update, `attach --fork` runs that offline check once with the fork's `PATH` (`rl doctor --verify-conversion claude`, `codex` or `pi`) and asks `fork-checkpoint` again. If the check passes with a `! ` warning line, `attach --fork` still asks `fork-checkpoint` again and goes by that answer, showing Ringleader's refusal together with the last `! ` line if it still refuses. `rl` is taken from your `PATH` or the clock's, and its verification record from Ringleader's default place. Name others in the sync config:

```toml
[fork]
ringleader = "~/example/bin/rl"
verified = "~/example/verified-targets.json"
```

**Environment folders.** `attach --fork` builds a minimal environment (`HOME`, `LANG`, `PATH`) and forwards only two caller variables on top:
- `XDG_DATA_HOME` is passed to every `rl` call (including discard) and sets the default verification file (`$XDG_DATA_HOME/ringleader/verified-targets.json`, falling back to `~/.local/share` when unset or empty, matching Ringleader), so Ringleader reads the caller's exclusion list, registry and verifications.
- `CODEX_SQLITE_HOME` is passed to `rl` and to capture. When set there, in the launcher file (`[env]` or `[codex.env]`), or in the agent's Bellhop config entry, Codex forks are refused; Claude Code and Pi agents are unaffected.

**When it refuses.** The line says why and what to do. The launcher file, its programs and its secrets are checked before anything is copied. Before opening any transcript (live, ended or archived), `attach --fork` asks Ringleader (`rl data exclusions --check`) whether the session is on its exclusion list, and refuses without opening the file if the check fails or times out (an older Ringleader without `--check` continues so `fork-checkpoint` enforces the list itself). For Codex, after reading only the first row (`session_meta`) of each rollout part, every parent or session ID named in that header is checked the same way before reading further. If the **running** session is excluded (from `--check` or `fork-checkpoint`), the refusal is final; an excluded **ended** session (from `--check`, `rl session locate` or `fork-checkpoint`) is skipped without opening it, and the status line notes that one was skipped. If `rl session locate` exits 1 (unreadable registry or exclusion list), times out or returns an unusable document, `attach --fork` refuses at once without opening anything. If Ringleader answers `registry_busy`, `attach --fork` repeats once with the same operation ID and copy without discarding first, accepting `already_created` as success and discarding after a second busy refusal. Failures that affect every session alike — no writable capture directory outside every harness home, Codex configured with `sqlite_home` or `CODEX_SQLITE_HOME`, a newer Codex state database than Slime Mold supports, no running tmux server (or live agents split across multiple tmux servers), or Ringleader missing or its check failing — are refused at once rather than retried across older sessions. No new fork is made where `attach` would not [start an agent](#starting-an-agent-to-attach-to-it) either: without a terminal, from inside an agent's session, or while starts are paused. You can still return to a running one, also when the original is not running or moved to another harness. It also refuses an agent whose current config is on Antigravity (or another unsupported harness) with no earlier session on Claude Code, Codex or Pi that can be copied, has a wrong effort (including `persistent` for Codex) or unusable start command, or has no running or earlier session (within the last 10 tried ended launches) that can be copied (for example because none has a completed turn, all are excluded, damaged, compressed `.jsonl.zst`, over 128 MiB, or on an unsupported harness or missing engine), and when Ringleader's check of the harness fails or times out (printing the reason, such as a missing `node` for Pi, and the command to repeat it). The exit statuses are those of `attach`; 3 means that the fork may have been started, so repeat the command before you use `--new`.

### Opening a fresh side session of an agent

`attach NAME --side [--topic TEXT]` opens a new, empty session with the role, model and effort of a configured Claude Code, Codex or Pi agent, beside the running one, and attaches you to it. Every call opens another one. The agent itself is left alone: its session, its Bellhop binding, its handle and its files are untouched, and it does not have to be running.

```text
slimemold attach lead-a --side --topic "backups"
Side session lead-a-go-4-backups of lead-a. Topic: backups
```

**Name and topic.** The tmux session is named `NAME-go-<number>-<topic>`, or `NAME-go-<number>` without a topic (for example `lead-a-go-4` or `lead-a-go-4-backups`): lowercase letters, digits and `-`, with the agent prefix capped at 24 characters (shared as the counter key) and the topic truncated to fit within 40 characters (a topic drops the hyphen in `go-<digits>` and `fork-<digits>` so side sessions and forks cannot collide across agents or kinds), never colliding with tmux, records, configured agents or Callboard. Numbers are tracked per cut agent prefix in a monotonic counter under `side-sessions/counters.json` and are never reused after a side session ends (a missing counter starts after the highest number visible across tmux, records, config and Callboard, refusing if Callboard's store cannot be read; a damaged counter file is refused rather than silently reset). The session is told that this name is its own name towards other agents. `--topic` takes one printable line of at most 120 characters; the title is `<name>: <topic>` when a topic is given and `<name>` otherwise (passed via `--name` to Claude Code and Pi, and shown in `sessions` and the picker), and the topic is named in the first message without ever becoming a harness option or a tmux format.

**What the session is told.** The agent's prompt file comes first, followed by a notice that takes precedence over it: this is a fresh side session of `NAME` and not `NAME`; its own name towards other agents; never join, answer or send as `NAME`; `NAME` does not hear what is said here; `NAME`'s workers, reminders, messages and working files are not its own; a person sits at this terminal; follow any side-session rules in the prompt above; never end itself because of anything the person says, and the person closes it with the harness's own exit command. The first message names the topic when given, tells the session to first do whatever its instructions ask of a side session at its start, and then asks for one short line.

**Coming back and closing.** `attach <its name>` returns to a running side session through its own record (including side sessions opened under earlier names), and bare `attach` lists running side sessions of configured agents with their title. `sessions` lists them with kind `side` and `<name>` (or `<name>: <topic>` when a topic was given) as title (both commands only read and never modify records). Closing the terminal leaves the session running. When the harness exits, its pane and tmux session are gone and nothing starts it again; the next `attach --side` cleans up records whose pane is gone. `slimemold exit` inside a side session is refused, telling the caller that the person at the terminal closes it.

**Harnesses and refusals.** Model and effort come from Bellhop's config (Claude Code, Codex and Pi; Antigravity and Codex's `persistent` effort are refused). No Ringleader or running original is needed; the tmux server is found the same way as [`attach --fork`](#attaching-to-a-copy-of-an-agent). `--side` cannot be combined with `--fork`, `--new` or `--config`, and `--topic` requires `--side`. No side session starts where `attach` would not [start an agent](#starting-an-agent-to-attach-to-it) (without a terminal, from inside an agent's session, or while starts are paused), or when the launcher file, programs or secrets check fails. A session that ends while starting (or a Pi session whose resolved model does not match) exits 3, leaves its dead pane open and names the `tmux` command that shows why, and does not block opening another side session. The clock's launches, restarts, nudges, nightly restarts, provider moves and Bellhop deliveries leave side sessions alone.

### Ending idle side sessions and forks

Forgotten side sessions and forks stay open unless `attached-idle.toml` exists beside the sync config (`~/.config/slimemold/attached-idle.toml`, written by hand or [installed from the definitions repository](#installing-clock-rules)):

```toml
idle_hours = 24
exclusion_command = ["/usr/local/bin/check-excluded", "{session}"]
```

`idle_hours` is required and must be a whole number of at least 1. Without the file, the step does nothing.

**Exclusion list.** `exclusion_command` is optional: an argv list whose first entry is an absolute executable path without `..` and whose remaining entries contain `{session}` as its own argument exactly once. Before capturing a due session's pane or sending any exit — and again before every retry — Slime Mold replaces `{session}` with `<harness>:<session ID>` and runs the command directly (closed stdin, 5-second limit within the session's budget). Exit 0 with one JSON object carrying `"excluded": false` lets the step proceed; `"excluded": true` leaves the session untouched (no pane capture, no input) and writes one `excluded` event in the clock history (not in the daily digest). Any other outcome (non-zero exit, missing or unreadable program, timeout, invalid or oversized JSON, missing or non-boolean `"excluded"`) counts as not known: the session is left untouched without capturing its pane, reported once as `unclear` in the daily digest, and checked again on later ticks. Without `exclusion_command`, no check runs; it is the site's duty to configure `exclusion_command` wherever an exclusion list exists.

**When it runs.** The check runs as the final step of each `clock-tick`, after scheduled launches, jobs and watches. It has a 45-second overall budget and a 10-second per-session budget, and isolates failures per session so one hung or failing session cannot hold up the rest of the tick or other sessions. `slimemold tick` without `--apply` previews due and unclear sessions without sending input or changing state.

**What it may end.** Only side sessions and forks that Slime Mold itself opened, proved by its own record, the tmux server identity and socket, the `@slimemold_fork` pane mark, and the live harness process start time, and verified again right before ending. Anything overlapping a live or starting Bellhop binding (including its process tree), and any session Slime Mold did not open, is left alone.

**What keeps a session open.** A session is left alone during its startup grace period (120 seconds), when HooklineSinker reports it is not in phase `idle` (`working`, `permission`, `compacting`), has a pending question (`awaitingUser = true`), has active subagents (`activity.subagents > 0`) or an active tool, or received a message (`lastPromptAt`) within `idle_hours`. HooklineSinker omits `lastPromptAt` when unknown (including on older HooklineSinker versions and pre-upgrade records); any session without `lastPromptAt` is left alone and reported once (an explicit `null` with `running = true` and `activity.turns = 0` counts from start only if reported). If an overdue session has optional `activity.backgroundTasks` or `activity.scheduledWakeups` above zero (or invalid), it is left alone and reported once as `unclear` with a count-free reason so a changing count does not report again; when absent or zero, those fields do not keep the session open. An attached tmux client does not protect a session.

**Normal exit and retries.** Before sending input, Slime Mold captures the pane and cursor and verifies the harness is at an empty prompt box (matching full-width borders with optional session title on top, no unsent draft, no open dialog or selection below). For Pi, Slime Mold sends a single `Ctrl-D` through an atomic tmux `if-shell` guard checking the server, pane, mark, live state, cursor position and that the pane is not in copy mode. For Claude Code and Codex, Slime Mold requires a visible cursor (`cursor_flag = 1`), types `/exit` under that guard, re-reads the pane to prove the box holds exactly `/exit` with the visible cursor right behind it and no draft, selection or dialog, and only then sends `Enter` under a fresh guard; if verification fails it holds without clearing the line or typing a second time. Before typing, Claude Code also treats all-dim (SGR 2) next-prompt suggestions behind the cursor at column 2 as empty; if any text remains behind `/exit` after typing, no `Enter` is sent. The guard cannot exclude someone typing in the exact instant between the capture and the guarded send; in Pi, if a draft appears and the cursor returns to the same cell in that instant, `Ctrl-D` may delete one character forward without submitting or exiting. An attached tmux client alone is not a reason to hold, so an idle session with a forgotten terminal attached is still ended. If a draft, open dialog or copy mode is present, it sends nothing and reports `unclear` once. It never sends a signal, and `slimemold exit` inside a side session stays refused. After a short wait (5 seconds), a confirmed exit updates the durable record under `attached-sessions/` (so `sessions --recorded` includes it immediately) and emits an `attached-idle` event naming the session, its session ID and the command to reopen the conversation (`claude --resume`, `codex resume`, or `pi --session`, with its harness home variable when set). If the session stays open, it is left running and retried on later ticks; after three failed tries it is reported once as stuck. State is stored in `attached-idle.json` (locked by `attached-idle.lock`) in the clock state directory and resets if the person writes to the session again; if `attached-idle.json` is unreadable, the step reports `ledger-unreadable`, ends nothing and leaves the file for repair. Ordinary `ended` and `unclear` notices go only into [`digest.toml`](#daily-digest) (no room alert and no agent copies); `stuck` and `ledger-unreadable` notices go to [`alerts.toml`](#alerts), [`alert-copies.toml`](#copies-for-agents) and [`digest.toml`](#daily-digest).

**Rolling back.** An older build ignores `attached-idle.toml`, `attached-idle.json`, `attached-idle.lock`, `attached-idle` events in history, and `attached-idle-events` in `digest.json`, so the clock needs no preparation. Its rules install, however, refuses a commit holding `rules/attached-idle.toml` (`refused rules entry`) or a manifest listing it (`unknown managed files in manifest`), without changing anything. To keep rules installable on an older build, remove `rules/attached-idle.toml` from the repository and delete the link beside the sync config, then run `slimemold sync --rules-commit FULL_COMMIT_ID` on this build until it reports `attached-idle.toml: forgotten`, before rolling back.

### Restarting an agent now

```sh
slimemold restart lead-a               # preview: what would happen; writes nothing, asks nobody
slimemold restart lead-a --apply       # restart it now
slimemold restart --all --apply        # restart every running agent, a few at a time
slimemold restart lead-a --apply --force        # and end its session if it does not exit in time
slimemold restart lead-a --apply --force-unseen # as --force, also where the notice was never found in the transcript
slimemold restart --all --apply --json # one JSON document on stdout, progress on stderr
```

`restart` gives an agent the treatment of its [scheduled restart](#scheduler), right away: the same notice, the same 270 seconds, the same start through Bellhop, the same journal and run history. It ends no session itself unless `--force` or `--force-unseen` is given. The new session starts on the definition the last `sync` rendered. The schedule file is only read.

**What happens to one agent.**

1. It gets the clock's restart notice, which asks it to save and exit.
2. When its session has gone, the replacement is started.
3. If it still runs after 270 seconds, it is left alone, and its line names the command that would end it. Should it exit within the next half hour after all, the clock starts the replacement.
4. The start is tried again for up to 150 seconds, at most three times when it plainly fails.

When Bellhop's view of the agent is unclear, as in the moment a session exits, the command looks three times within 20 seconds before it gives the agent up.

**With `--force`** a session that still runs after 270 seconds is ended by closing the tmux pane that Bellhop recorded for it, and the agent is started again. **That cannot be undone, and work the session has not saved is lost.** The rules are those of [`cycle shutdown --force`](#with---force): the pane must still hold exactly the process that was asked and no other agent's session, and the session must have had its notice for 60 seconds; one that got it late gets the rest of that minute. `--force-unseen` also ends a session whose notice was never found in its transcript, such as one that hangs. A session for which no notice could be stored is not ended by either. Running the command again with one of them asks the session once more and waits the 270 seconds again. Each forced end is written to the run history, which sends the [alert](#alerts) for forced ends, and to `restart.forced.json`.

A named agent that is not running is started. `--all` takes every agent of the clock's own sync config that is running and leaves the others alone, also one that ends by itself before its turn. The exception is an agent that an earlier, unfinished `restart` asked to exit and that the clock has not started since: it is started.

**The order of `--all`.** At most three agents are restarted at a time, and never more than half of those to be restarted (one at a time for up to three). The next group begins when the last one is back. The agents defined under one directory are spread evenly over the order, so that they are not down together. If an agent does not come back, the groups after it are left alone, since whatever kept it down could take the whole fleet down. An agent whose old session was not ended still runs, so it does not stop the others. A scheduled start or restart that falls due meanwhile is done between two groups, and so is the start of an agent that was left alone and has exited since.

**The daily restart.** A scheduled restart of the agent whose slot window is open when the command finishes counts as done, so it does not run a second time. Any other one runs as usual, also when it comes ten minutes later. If the clock is at work, the command waits for it, up to 10 minutes. An agent the clock restarted in that time is `already restarted`. A restart the clock has asked for, with at least 270 seconds of its window left, is joined without a second notice; one with less time left gets a new notice.

**Who may run it.** It refuses for the same reasons about its caller as [`cycle start`](#starting-the-fleet-again): standard input must be a terminal, and the command must not run inside an agent's session. Those catch mistakes and are no barrier against a process on the same account; it gives such a process nothing it could not do with tmux and Bellhop directly. An agent must be on the [recipient list](#the-recipient-list), and on the administrator’s if there is one: a named one that is not is refused, and `--all` leaves it out and says so. While starts are [paused](#service-pause) the command refuses. A pause set while it runs is looked at before each group, also after a wait for the clock, and before each forced end and each start. No `cycle` command, `attach` start or second `restart` runs beside it. The preview has no such conditions, but names a pause.

**The output.** One line as each step is taken, one result for each agent, and a last line that counts them:

```text
lead-a (0a0a0a0a): asked to save and exit
lead-a: restarted (session 1b1b1b1b)
1 of 1 agents have a fresh session.
```

| Result | Meaning |
|---|---|
| `restarted` | a new session runs; the line says so if the old one was ended by force |
| `started` | it was not running, and now is |
| `already restarted` | the clock did it meanwhile, also after the agent was first reported as `not restarted`, or an earlier run of the same interrupted `--all` did |
| `not running`, `left out` | only with `--all`: left alone; an agent that [waits for its provider](#when-a-provider-runs-out) is `left out` |
| `not restarted` | its old session still runs, or it was not asked, as when it waits for its provider; the reason follows |
| `not back` | no new session was confirmed after its old one was gone, or its group ran out of time; the reason follows |
| `not reached` | nothing was done to it: an earlier group stopped the run, starts were paused, or the clock did not let go; the reason follows |

With `--json` the document has `schema_version` 1, `apply`, `restart` (the ID of this restart), `held` (in a preview, the pause that would stop it), `all`, `groups`, `agents` and `finished`. Each entry of `agents` has `agent`, `result`, `detail`, `earlier_session`, `session` and `forced`. A preview lists in `agents` only those it would leave alone. A refusal prints no document.

| Exit status | Meaning |
|---|---|
| 0 | every agent that was to be restarted has a fresh session, or it was a preview |
| 1 | something failed: the installation, the policy, the schedule or a record could not be read, or everything was done but the run history could not be written |
| 2 | refused; nothing was done |
| 3 | not finished: at least one agent is `not restarted`, `not back` or `not reached` |
| 130 | interrupted with Ctrl-C |

**The history.** `slimemold log` shows a `restart-request` event, one `restart-result` per agent, and the `slot` and `phase` events of a scheduled restart. The request's `ending` is `force`, `force-unseen` or `null`, and its `asked_by` holds what the machine can tell: the account, the terminal, and the names of the programs the command was started through. It cannot tell a person from a program that has a terminal.

**Running it again.** `restart.json` in the clock's state directory notes which agents were asked. After an interruption, or an unfinished run, the same command continues: `--all` skips the agents that already have a fresh session, as long as the last step is less than an hour old. To restart one of them once more, name it. If the command was killed, an applied service tick takes over the agents that had been asked: it starts the replacement once the old session has gone, within the 30 minutes of a scheduled restart's recovery. An agent that was asked twice is taken over whichever notice it follows. The tick never ends a session and asks no agent. Until then the clock's own messages to that agent are held, the [nudge](#nudge) waits as it does around a scheduled restart, and `attach` does not start the agent. The same holds for a session that was left alone. An agent still down after that is started by its next scheduled `launch` or `restart`, or by running the command again.

**Limits.**

- One group holds the clock's lock for as long as it takes, usually under 6 minutes and at most 25. The clock's other ticks and nudges report `busy` meanwhile. In the extreme case a scheduled start whose whole window falls into that time is missed.
- A pause ends the command's waits within seconds, so a [shutdown on request](#a-shutdown-on-request) made with it can go ahead. An agent that was asked and still runs is left alone. One that has exited stays down until the pause ends; the clock then starts it if less than half an hour has passed.
- A direct message to an agent that is between its two sessions can start it. The command then finds it running and starts no second one.
- An agent that opened a new session inside the same process, as some harnesses do on a clear command, is `not restarted`: run the command again.
- An unfinished restart appears among the health report's `restart_misses`, as a scheduled one does.

**Going back to an earlier Slime Mold.** The journal files are unchanged, so an earlier build reads them, and it ignores `restart.json`. It does not take over an interrupted restart: finish that first (run the command until it exits with 0), or start the agent by hand. For Codex agents run [`prepare-rollback`](codex-restart.md) as before. A rollback does not bring back a session that was ended.

### Before the machine goes down

```sh
slimemold cycle status
slimemold cycle status --json
slimemold cycle status --repo ~/notes --split-repo ~/state.git ~/state
```

`cycle status` answers one question: is anything still running or unsaved? It changes nothing. It prints whether starts are paused, every live Bellhop binding and verified local unmanaged session, what the [leftover-session](#leftover-sessions) observation says, and every git worktree that holds work found on no remote: changed or untracked files, whatever git is configured to show, or commits that no remote branch contains. The worktrees are those of each configured working directory that is a checkout (`default_cwd` and each agent's `cwd`) and of the checkouts directly inside one; `--repo` adds another repository, and `--split-repo GIT_DIR WORK_TREE` one whose git directory is kept apart from its files.

It uses the same session discovery as `slimemold sessions`, without probing tmux panes. Bellhop itself is not asked, because its listing can start a delivery. Unmanaged sessions are shown separately and count as still open, but are never targets of `cycle shutdown` or `cycle start`.

A binding whose recorded process is no longer running, by process ID and start time, is listed apart under `Bindings whose process has ended` and does not count as a session still bound: that is the same test by which `cycle shutdown` calls a session ended. A harness can leave such a binding behind when it exits. While it is there the leftover-session observation is usually `partial` with the issue `unmatched_live_binding`, which still counts as open; the text names the observation's status and issue codes whenever it is not a plain `ok`. A binding that records no process, or any binding while the process list could not be read, stays among the bound sessions.

It ends with what is open, or with `Nothing is open among what was checked.` Starts that are not paused count as open, since a message could start a session a moment later. What could not be read counts as open too, and is named on stderr: an unavailable reporter, unreadable bindings or a missing working directory are not an empty list. Below that it always lists what it does not check: unmanaged sessions that the reporter cannot show or whose local process could not be verified, whether the remotes still hold the branches (commits are compared with what was last fetched, and no remote is contacted), tmux servers and other processes the sessions left running, and repositories outside the configured working directories that no option named.

With `--json` the same is one document with `schema_version` 1 and the keys `paused` (true, false, or null when the pause policy could not be read), `sessions` (bindings not shown to have ended), `ended_sessions` (bindings whose process has ended, in the same shape), `unmanaged_sessions`, `leftovers`, `worktrees`, `problems`, `unchecked` and `open`. In `unmanaged_sessions`, the `agent` field is the session's display name.

### Bringing the fleet down

```sh
slimemold cycle shutdown                # ask every bound session to save and exit, wait up to 10 minutes
slimemold cycle shutdown --wait 120     # wait 120 seconds
slimemold cycle shutdown --force        # after the wait, close the tmux pane of each asked session that still runs
slimemold cycle shutdown --force-unseen # as --force, also where the notice was never found in the transcript
```

`cycle shutdown` is for the person who looks after the fleet. It asks each session Bellhop has bound to an agent to save its work and exit, and waits for their processes to end. It ends no session itself unless `--force` or `--force-unseen` is given; read [With `--force`](#with---force) before using either, because what they end cannot be undone.

**What stops an agent from running it.** One thing: the [pause](#service-pause). The command refuses unless the pause marker is set, and only the administrator can set it. It also refuses when standard input is not a terminal, when any bound session's process is among its parent processes (through any wrapper), and when it cannot establish who is calling. Those catch mistakes; they are not a barrier, since a process on the same account can give itself a terminal or detach from its parents. So a machine with no `pause_marker` in the clock policy cannot run the command at all. With the pause set, nothing restarts or wakes a session while the others leave.

**What it sends.** It checks that the administrator's policy and the [recipient list](#the-recipient-list) have at least one agent in common (refusing if not), and sends as the clock to those agents and to every configured agent of the clock's own sync config (`agents_dir`), including one you started with [`attach`](#starting-an-agent-to-attach-to-it). A bound session whose agent is neither (such as a hand-written entry in Bellhop's config outside the sync config) is not asked, and unmanaged sessions are never asked or ended. Each asked session gets one stored Callboard message and one keyed Bellhop ring for exactly that session, through the same code a scheduled restart uses and with the same urgency `now`, with no replacement to follow. The message names the shutdown's ID and the session, says until when it is valid (12 hours from the shutdown's start), and asks the session to push its branches, save its memory and state, mark itself away and run its exit command.

**The record.** `cycle.json` in the clock's state directory is written before anything is sent. It holds the shutdown's ID and, for each bound session, its agent, harness, bound process and how far asking it got. A session can check a request against it, though any process on the account can write that file, so it shows a request is consistent, not who made it. The record is what a later start reads to know what was running. Only one `cycle` command runs at a time.

**What "ended" means.** A session has ended when the process Bellhop bound it to, identified by process ID and start time, is no longer running. The sessions and their processes are read from Bellhop's store, as [`cycle status`](#before-the-machine-goes-down) reads them; the end of a session is read from that store and not from Bellhop's listing, which can start a delivery. A session whose binding records no process is asked like the others, but its end cannot be confirmed and the command says so. Other processes a session started are not looked at here, except for a session the command ended by force: run `cycle status` afterwards.

**The output.** One line per session, named by agent and the first eight characters of its session ID, each printed as soon as it is known: `asked, still running`, `ended`, or why it was not asked or its ring is not confirmed. Then the wait, with a line as each asked session ends. Sessions that were not asked are not waited for. After the wait the bound sessions are read once more: one bound meanwhile is named, is not asked in this run, and keeps the result at exit status 3. The last line says that all sessions have ended, or names those that have not and what to do next. With `--force`, the lines described under [With `--force`](#with---force) come between the wait and the last line.

| Exit status | Meaning |
|---|---|
| 0 | every recorded session has ended, by itself or by force, or no bound session was found |
| 1 | something failed: the installation, the policy or the record could not be read |
| 2 | refused; nothing was read into the record and nothing was sent |
| 3 | not finished: at least one session has not ended, was not asked, cannot be confirmed, or was bound during the run; also a session that this or an earlier run began to end by force and of which a noted process still runs, one that was left alone or could not be observed afterwards, and a record of forced ends that could not be checked |
| 130 | interrupted with Ctrl-C; the record is saved at every step, so running it again continues. If a session was being checked or ended, a line says so and names `cycle.forced.json` |

**Running it again** continues the same shutdown for 12 hours: a session that has ended is shown as ended and one that appeared meanwhile is asked. A session already rung is asked about again under the same key, for which Bellhop pushes nothing a second time and only reports what became of the first ring; if that ring failed, also after Bellhop first accepted it, it is tried again under a new key. A notice whose reply was lost or unreadable is looked up in the conversation before it is posted again. A session ID now bound to a different process than the one that was asked is asked anew. Before a stored notice is rung, the agent is checked again against the agents this run may ask. A record older than 12 hours is moved to `cycle.previous.json` and a new shutdown begins. A record that cannot be read stops the command before it sends anything and is left as it is; move it away to begin anew.

#### With `--force`

After the wait, the command itself ends the asked sessions that still run, by closing each one's tmux pane. Run [`cycle status`](#before-the-machine-goes-down) first and read what is not saved. `--force` and `--force-unseen` need `--wait` of at least 90 seconds, and only one of the two can be given. The command says before the wait that sessions will be ended, and Ctrl-C during the wait stops before anyone is. The options are matched whole: `--forc` is an error, not `--force`.

**What cannot be undone.** Closing a pane hangs up every process in it. The session's running turn is gone, with anything it held in memory and had not written to a file. A commit, rebase or push it was in the middle of is cut off and can leave a lock file or a half-finished rebase behind. The pane's scrollback is gone, and with it the window and the tmux session if this was their only pane, so `slimemold attach` can no longer show what the session did. A program someone started by hand in that pane is hung up with it. Files in the worktrees stay as they are; no worktree is touched.

A session is ended only when all of this holds:

- **It was asked in this run.** Bellhop accepted a ring for exactly this session in this run of the command (including a configured agent outside the [recipient list](#the-recipient-list)). A session asked by an earlier run that could not be asked again (its agent is no longer allowed, Bellhop did not answer, or Bellhop's reply was about another notice) is named and left alone, also under `--force-unseen`.
- **It had the notice for a minute.** It still runs after the wait, and this run saw Bellhop report the notice as found in its transcript at least 60 seconds before the session is ended. The count starts anew in every run, from the first look at which Bellhop reports the notice as found, and stays valid if Bellhop stops answering later. A notice Bellhop only sent is not enough, since a push that timed out is stored as sent too. Bellhop holds a ring while a session is busy, so a notice can arrive late in the wait; that session stays, and the line says how long ago the notice was seen and to run the command again. A session whose notice Bellhop never reported, because Bellhop did not answer or does not know the ring, does not count as shown.
- **It is still the session that was asked.** The pause is set, Bellhop still binds that session to that agent, and its process is the one recorded when it was asked, by process ID and start time. This is checked before the record below is written and once more immediately before the pane is closed; when that check finds more processes in the pane, they are written into the record and everything is checked a third time. The pause, the binding and the process are then read one last time, after the last look at the pane and as the last thing before tmux is asked to close it. A session that ended meanwhile is reported as ended, not as forced.
- **Its pane is proven.** tmux, on the socket Bellhop recorded, lists the pane Bellhop recorded, and the session's process runs under that pane's first process. When tmux cannot be read, no pane was recorded, the pane is not listed, or the process is somewhere else, the session is left alone.
- **The pane is its own, as far as can be told.** No other bound session has a process in the pane or has the pane on record, every bound session has a process on record, and the command does not run in that pane itself. Programs that are not bound sessions cannot be told from the session's own processes; they are hung up with it. Only Bellhop's live bindings are read, so a session Bellhop has bound in another state is not seen either.

**Asking Bellhop during the wait.** Under these options the command runs `bellhop status` for the notices every five seconds. Like any Bellhop command that is not read-only, that starts Bellhop's drainer when it has work, so a message Bellhop still holds for any session can be delivered during the wait, not only the notice, and Bellhop may update its own bindings. Without these options Bellhop is not asked after the rings are sent.

`--force-unseen` drops the minute and nothing else: every session asked in this run that still runs after the wait is ended, however briefly it had its notice and also when the notice was never found. The session's line says so when it had the notice for less than a minute or the notice was never found, and its entry holds the time as `shown_for`. It is for a shutdown nobody watches, where one session that never took its notice must not hold up the rest.

**From one rung to the next.** The two options are two rungs of one ladder, so that one session never holds up a shutdown. `--force` ends the sessions that had their notice for a minute. A session it leaves because Bellhop never found the notice, or could not say, is named with that reason and with the next step: run the command again with `--force-unseen`, which goes through the wait again and then ends it whether or not the notice arrived. One run never climbs both rungs by itself: the person at the terminal decides whether a session that may not have seen its notice is ended. A shutdown the clock serves [on request](#a-shutdown-on-request) ends no session yet.

**Every forced end is reported.** For each session whose pane this command closed, or cannot say it left open, it writes one `cycle-forced` event to the run history, with the time it was written. The event holds the shutdown's ID (`cycle`), `agent`, `session`, `harness`, the `rung` the session was ended on (`confirmed` when it had its notice for a minute, `unseen` otherwise, whichever option was given), `shown_for`, `began` (when this end was begun), `status` (`ended`, `still running` or `not observed`, as in the record below), `closed`, and what was on no remote in all of the fleet's worktrees when the run began to end sessions: `unsaved`, the lines, and `unread_places`, how many places could not be read. That list is the fleet's, not the session's. A pane tmux says it left alone is no forced end and gets no event. An end that an interrupted run left open gets its event from the next `cycle shutdown` of the same shutdown, by hand or [on request](#a-shutdown-on-request), which first records it as `not observed`; a shutdown with a new ID does not look at it. The write waits up to five seconds for the history; if it still fails, the command says so and no alert reports that end, which stays in the record of forced ends.

With [alerts](#alerts) on, the nudges after the fleet runs again send one message per event, in the history's order together with failed runs and three per nudge. The key is `slimemold-forced-<shutdown>-<session>-<history row>`, so a session that is tried twice is reported twice. The message says what was seen (ended, pane closed but processes left, or closing not confirmed), when the end began, the rung, how long the session had its notice, and up to three lines of that unsaved work with a count of the rest, so that someone finds out why the session did not leave. An event that cannot be read is reported by its row. A build without this change skips these events, and its alert position moves past them.

**One step inside tmux.** The pane is the only way this command ends a session; it signals no process. The close is a single tmux command that closes the pane only if its first process is still the one that was checked (`if-shell` on `pane_pid`, then `kill-pane`), so a pane that was replaced since the check is not touched. tmux answers which of the two it did. When it left the pane alone, the session is left alone. When it did not answer or failed, the command cannot know whether the pane was closed: it still looks at the noted processes, and the line and the entry say that tmux did not confirm the close.

**What "ended by force" means.** tmux hangs up what runs in a pane it closes. Before closing it the command notes every process under the pane, at both checks, writes them into the record, and calls the session ended only when none of them is left, looking once a second for up to 15 seconds. A process that ignores the hang-up keeps the session from counting as ended: the line says how many are left and names up to eight process IDs. For a Codex session the noted processes include its server, which Bellhop's wrapper stops once the terminal has gone. A process started in the pane after the second check is not among them.

**Later runs.** Every `cycle shutdown` of the same shutdown, with or without these options, looks at the processes noted in every entry that is `ending`, `still running` or `not observed`. While one of them runs, the session is named, with whether tmux confirmed closing its pane, the last line lists it as not ended and the exit status stays 3. An entry that an interrupted run left at `ending` becomes `not observed`, with a note that the run stopped; whether its pane was closed is then known only from its processes.

**The record of forced ends.** `cycle.forced.json` in the clock's state directory holds the shutdown's ID and one part for each run that reached the point of ending sessions. Each part has the time, which of the two options was given, the work found on no remote at that moment in the fleet's working directories (what `cycle status` lists without `--repo` or `--split-repo`), the places that could not be read, and one entry for each session asked in that run that still ran: agent, session, process, how long it had the notice, the outcome, and as `closed` whether tmux confirmed closing the pane. An entry is written as `ending`, with the pane and its processes, before the pane is closed; if that write fails the session is left alone. Afterwards the outcome is `ended`, `still running` or `not observed`. A session that was not ended has `left alone` with the reason, or `ended by itself`. Under these options the command reads the record before it asks anyone and stops if it cannot; without them, a record that cannot be read is said after the last line and keeps the exit status at 3. If the record cannot be written after the wait, or would pass one mebibyte, nobody is ended; a session whose own entry cannot be written later in the run is left alone. Moving such a file away lets the command start a new one, and the processes noted in the old one are then no longer looked at. The file of an earlier shutdown becomes `cycle.forced.previous.json`, replacing an older one, and the command says so.

**What is said.** After the wait, a line for each session for which no ring was accepted in this run. Then the work on no remote (or `none found`) and the places that could not be read. Then one line per session: `ended by force: its tmux pane was closed and every process noted in it is gone`; `ended`, when it left by itself; `ended: every process noted in its pane is gone, though tmux did not confirm closing its pane`; `not ended:` with the reason and whether to run the command again or close the session yourself; that its pane was closed and some processes still run; that tmux did not confirm the close and some still run; or that the processes could not be listed since. Then how many were ended by force with tmux's confirmation, how many are not confirmed ended, and where the record is. The last line and the exit status count a session as ended only in the first three cases. A forced session stays in `cycle.json`, so `cycle start` starts its agent again when it is on the recipient list.

### A shutdown on request

The administrator can have the clock do the asking, with nobody at a terminal, by putting the request into the pause marker itself. The marker is then one JSON object of at most 4096 bytes: the pause record the [health contract](health-contract.md#pause-marker) describes, with two fields added:

```json
{"by": "admin", "at": 1800000000, "reason": "power off", "request": "shutdown", "id": "5f0c1d2e3a4b5c6d7e8f9a0b1c2d3e4f"}
```

`at` is the Unix time the marker was written, and the request counts from it: write the marker anew to ask during a pause that already stands. `id` is 32 lowercase hexadecimal digits, new for each request. The marker must be a regular file the shared user can read, does not own and cannot write, through its mode bits or an access control list, and that neither group nor others can write. Write it by rename, with mode 0644. [`slimemold-fleet stop`](../watchdog/README.md#stop-and-start-the-fleet) does all of this, and `slimemold-fleet start` removes the marker again. A marker that does not mention a request is a pause and nothing more, whatever it holds and whoever may write it. The one exception is a marker the clock may not read: it cannot tell whether that one asks, so it reports it on every tick.

While that marker exists, each applied service tick does what `cycle shutdown --wait 0` does, limited to the [recipient list](#the-recipient-list) (and the administrator's list if there is one): it records the shutdown in `cycle.json`, dated from `at`, asks every bound session on that list that is still running, leaves configured agents outside the list unasked, and reads which have ended. It does not wait. Sessions not asked yet come first; a tick stops asking further sessions once it has spent two minutes, and the next tick goes on from there. This repeats on every tick until the marker is removed or `at` is 12 hours old, also after every session has ended: a session someone starts during the pause is asked as well. It ends no session: one that does not leave stays until someone closes it. If a run by hand ended sessions by force earlier in the same shutdown, the tick looks at those ends as every later run does: a session whose noted processes still run is reported as not ended, an end left open is recorded as `not observed` with its event, and a record of forced ends that cannot be read is a problem in each tick's event.

Removing the marker stops the asking; it does not take back a notice already sent. A session that reads its notice later still acts on it, until 12 hours after `at`.

Each such tick prints one `cycle-request` event after its `paused` event and writes it to the run history, where `slimemold log` shows it. It carries `request` (the request's `id`, when the marker could be read as one) and a `status`:

- `ended`: every recorded session has ended. `cycle` is the ID of the shutdown in `cycle.json` and in the notices, and `sessions` how many it records, which is 0 when none was bound.
- `unfinished`: as `ended`, with `not_ended`, one object per session that has not ended (`agent`, `session`, `asked` as `cycle.json` records it, and `process`: `running` or `unverified`), `problems`, what stood in the way, such as a binding without a session ID, and `reason`, both in a few words.
- `busy-lock`: another `cycle` command is running; the next tick tries again.
- `refused`: nobody may be asked, and `reason` says why.
- `ignored`: `reason` says why: `at` is in the future or 12 hours old, a field is not as described above, the marker mentions a request but is not one JSON object within the size limit, the clock may not read the marker, or the shared user or others could have written it.
- `error`: asking failed, and `error` says how. This one is printed on stderr. The next tick takes the request up again; sessions already asked stay asked.

Preview, nudge and poll never act on a request. If a shutdown a person began is still recorded, the request continues that record: `cycle` then differs from `request`, and the notices keep the earlier ID and its 12 hours. While a tick is asking, a `cycle` command typed by hand is refused with `another cycle command is running`; run it again a moment later. Once the pause is lifted the clock starts the sessions again by itself: see [the start after a shutdown on request](#the-start-after-a-shutdown-on-request).

Two limits. The watchdog's own `pause` boots out the clock's LaunchAgent where its example configuration is used, and then no tick runs to serve a request: a request needs a pause that leaves the clock loaded. And `cycle.json` and these events are written by the shared user, so they tell another account what the clock saw, not that the sessions are gone: check the processes before powering off.

### Starting the fleet again

```sh
slimemold cycle start               # start the agents the shutdown recorded; the whole run takes up to about 5 minutes
slimemold cycle start --wait 600
```

`cycle start` is for the same person, after the machine is up and they have logged in. It starts the agents whose sessions the shutdown recorded and that are not running, and reports which are running at the end.

**What it needs.** The shutdown's record, `cycle.json`, or `cycle.waiting.json` with the agents an earlier start left waiting for their provider; without either it starts nothing. Starts must not be paused: lift the [pause](#service-pause) first. It refuses for the same reasons about its caller as `cycle shutdown`, and those are again no barrier against a process on the same account; unlike the shutdown, no administrator-set marker stands behind this command. It gives such a process nothing it could not do with Bellhop directly.

**What it does.** Its first line names the shutdown, when it began and the agents in scope. An agent the clock may not message (missing from the [recipient list](#the-recipient-list) or the administrator’s) is left out and named in the result; it does not hold the result open. Then the command asks Bellhop once for all agents and sessions; unlike the shutdown it has to, because only Bellhop knows whether a binding is still usable. For each agent:

- a new, reachable session is `already running` and left alone;
- the session the shutdown recorded, still running, is not started and is not counted as running: close it or let it finish, then run the command again;
- an unclear state (Bellhop did not answer, a binding is still starting, or an earlier start failed in a way that may have left something behind) is `not started`, with the reason;
- an agent that is not running and [waits for its provider](#when-a-provider-runs-out) is `not started`, with the reason. It does not hold the result open. It is kept in `cycle.waiting.json`, and the next run after a `slimemold sync` has put it back starts it, whether or not this start finished or there was another shutdown in between. An agent [left out](#the-recipient-list) of a run stays in that file. If the file is damaged, the agents of `cycle.json` are started all the same, both files stay as they are, and the run ends with exit status 3 and names the file;
- any other agent whose session has plainly ended is started through Bellhop, as the clock starts one, without waiting for it to be ready. `starting` is printed before the request and its outcome after: `start requested`, `start failed` with Bellhop's reason, or `no clear reply`.

One agent's failure does not stop the others. The start message tells the agent that the fleet was shut down and is being started again, to read its memory and state, and that no task is assigned.

**Run it alone.** Nothing keeps another starter away while it runs. Bellhop can open a second session for an agent when two callers start it at the same moment, so:

- lift the pause and run `cycle start` as the very next command;
- send the agents it names no message until its last line, since a message to an agent that is not running starts it;
- keep the whole run clear of the clock's own starts of those agents. The clock can act on a scheduled `launch` or `restart` from five minutes before its time, and on a restart until its recovery has ended; staying clear from five minutes before each scheduled time until 45 minutes after it is a safe margin.

Afterwards, check for an agent with two sessions. `slimemold sessions` shows one row per agent and plain `tmux ls` only its default server, so neither shows a duplicate. Read the agent's `tmux_target` and `session_id` from Bellhop's store as shown under "An agent that stays unclear" below, and list the panes on that socket with `tmux -S SOCKET list-panes -a`. The pane Bellhop has bound is the one to keep, whichever is newer. Look at what the other one holds before closing it, and close it by ending its session from inside, not by killing the pane. `cycle shutdown --force` is no tool for this: a duplicate is not the session Bellhop has bound, so it is not asked and not closed.

**The wait.** `--wait` (default 300 seconds) covers the requests and the wait together. Each request gets at most the time that is left, and once the time is over no further agent is started; such an agent is named and a rerun starts it. So `--wait 0` starts nothing. The command looks at the fleet every five seconds and prints each agent as it is `running`. A start Bellhop refused is not waited for. One look can take up to about 25 seconds when Bellhop is slow, so the run can end that much later than asked.

**The result.** After the wait it looks once more, and only that look counts: an agent that came up and left again is not running. The last line says that all agents are running, or how many are, which are not back, which still run the earlier session and which could not be confirmed, each with its reason. That line is also sent to the [alerts](#alerts) room when one is configured, under a key of its own per run, and [copied to agents](#copies-for-agents) if any are named and not every agent is running; a report that cannot be sent is said on stderr and does not change the result.

| Exit status | Meaning |
|---|---|
| 0 | every agent in scope runs in a new session, or the shutdown recorded none; the record is now `cycle.done.json`. An agent that waits for its provider is not in this scope |
| 1 | something failed: no record, or the installation, the policy or the record could not be read |
| 2 | refused; nothing was started |
| 3 | not finished: at least one agent is not running, still runs its earlier session, or could not be confirmed, or `cycle.waiting.json` is damaged; the record stays |
| 130 | interrupted with Ctrl-C; the record stays, so running it again continues |

**Running it again** starts the agents that are plainly not running, each under a new random Bellhop key. An agent whose state stays unclear is never started by this command; it has to be checked and started by hand, as below. The record has no end of life for starting, so the first line is the place to check that it is the shutdown you mean.

**An agent that stays unclear.** The result gives Bellhop's state and reason for it. `slimemold attach` does not start an agent in such a state, so for a binding that is `failed` or stuck in `starting`, read what Bellhop recorded and check that nothing of it is left:

```sh
sqlite3 -readonly ~/.local/state/bellhop/bellhop.sqlite \
  "SELECT state, detail, session_id, tmux_target, pid, app_server_pid, process_started_at FROM bindings WHERE agent = 'lead-a'"
tmux -S /path/from/tmux_target list-panes -a   # is its pane still there?
ps -o pid=,lstart=,comm= -p 12345              # is that process, started at that time, still there?
```

When the pane and the process are gone, or the process ID now belongs to a process started at another time, start the agent with a first message. A Codex agent cannot be started without one:

```sh
bellhop launch lead-a --from slimemold-clock --prompt "Start after the fleet shutdown. Consult your standing instructions."
```

When something of the old session is still there, attach to its tmux pane and close it first.

### The start after a shutdown on request

A shutdown the pause marker asked for needs no `cycle start`. While a tick serves the request it keeps a note of the shutdown's ID, `cycle.requested.json`, next to `cycle.json`. This holds as well when the request continued a shutdown a person had begun. Once starts are allowed again, because the marker was removed or the machine came up without it, the applied service ticks do in steps what `cycle start` does in one run, each step at the beginning of the tick's run and before its scheduled work:

1. The first tick marks the note as asked and then starts the agents the shutdown recorded that are plainly not running, as `cycle start` does. It spends at most two minutes on the requests, checks before each one that starts are still allowed, and does not wait for the agents.
2. Each later tick only looks at the fleet. It asks nobody: once the note is marked, no agent is asked again, whatever came of the first step.
3. When every agent runs in a new session, or 300 seconds after the asking, the note is removed and the result is reported. After that no tick goes on with it, and `cycle start` is the way to continue.

A shutdown begun with `cycle shutdown` that no request joined leaves no note and is started by hand as before. Running `cycle start` by hand removes the note first: the person takes over, and the clock asks nobody for that shutdown again. Removing `cycle.requested.json` by hand calls the automatic start off. The note has no end of life: a machine that stays off for a week is started when it comes up. A request served again for the same shutdown, after the pause was lifted and set anew before the result was in, makes the note new: the agents that are then not running are asked once more when that pause ends.

Each step that has something to say writes one `cycle-start` event into the tick's run. It carries a `status` and, for `requested`, `back`, `overdue` and an `ignored` note that could be read, `cycle`, the shutdown's ID:

- `requested`: the first step was made. Agents not started then are not started later: those that still ran their earlier session or whose state was unclear, those whose turn came after the two minutes or after starts were paused again, and those whose start Bellhop refused.
- `back`: every agent in scope runs in a new session, or the shutdown recorded none, and the record is now `cycle.done.json`. An agent that waits for its provider is named in `reason` and needs `cycle start` later. `reason` is the last line `cycle start` would have printed, which says how many agents run.
- `overdue`: 300 seconds after the asking at least one agent is not running, still runs its earlier session or could not be confirmed; `reason` is that last line. The record stays for `cycle start`.
- `refused` or `failed`: the start could not be made or carried through, and `reason` says why. The note is removed. If it could not be removed, `reason` begins with `its note stays`, nothing is sent, and the next tick tries again. A `failed` start is not an `error` of the tick: the tick's own work goes on and its run stays healthy, so the alert and `slimemold log` are where it shows.
- `ignored`: the note was dropped and nothing was started, because `cycle.json` is gone or records another shutdown, or because the note could not be read.
- `busy-lock`: another `cycle` command is running; the next tick tries again.

`back`, `overdue`, `refused` and `failed` are also sent to the [alerts](#alerts) room when one is configured, each as one line that names the clock's start and, where something is open, says to run `slimemold cycle start`; all but `back` are also [copied to agents](#copies-for-agents) if any are named. A line that cannot be sent is a `cycle-start-report` error event on stderr.

When the note cannot be written while a request is served, that tick's `cycle-request` event carries one more field, `start`, with the text `not noted:` and the reason. Nothing else reports it: no start follows that shutdown, and it is started by hand.

Three limits. Nothing keeps another starter away while a tick starts the agents, as with `cycle start`: a message to an agent that is not back yet can open a second session for it, so after an `overdue` start check for duplicates as described above. A tick that is killed while it asks leaves the note marked as asked, so the agents it did not reach are named in the `overdue` result and are not started. And the note and `cycle.json` are files of the shared user: a process on that account can write both, also before it exits, and have the clock start the configured agents the record names once starts are allowed, or remove the note and so call the start off. The first gives it nothing it could not do with Bellhop directly.

## Development

```
just setup   # install dependencies and git hooks
just check   # lint, format check, type check, parallel tests with coverage
just release # cut a signed release tag with curtains; GitHub Actions publishes it
```

`just test` and `just coverage` run the Python suite across 6 `pytest-xdist` workers by default (capped to keep load bounded on shared machines); set `SLIMEMOLD_TEST_WORKERS` or pass `just workers=N test` / `just workers=N coverage` to change the worker count (`0` runs sequentially, `auto` uses all CPUs). Running `uv run --locked pytest tests/<file>.py -q` directly stays sequential. Tests that require host kernel capabilities unavailable inside an outer OS sandbox (nested macOS `sandbox-exec` or `setpriority`) carry the `host_capability` marker; they still run by default in `just test`, `just coverage`, and the pre-push hook, while `just test-sandbox` runs the rest (`-m "not host_capability"`) and `just test-host` runs only the marked subset.

`just release --dry-run` previews the version and changelog entry. The tag push runs `.github/workflows/release.yml`, which checks the tagged source and publishes the wheel, the sdist (with `uv.lock`) and `SHA256SUMS` as a GitHub release.

## License

[MIT](../LICENSE)
