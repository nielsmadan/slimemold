# Launcher internals and wrapper API

This page is for contributors working on `slimemold launch` and authors of custom wrappers calling Slime Mold's launcher Python APIs. For configuring and using `launcher.toml`, see [Secrets](user/secrets.md), [Sandboxes and private projects](user/sandboxes-and-private-projects.md), [Agent programs](user/agent-programs.md), [Commands](user/commands.md#launch), and [Configuration files](user/configuration-files.md#launchertoml).

## Three-stage launch sequence

`slimemold launch` replaces itself with `python -I -m slimemold.launch`, run by its own interpreter, so neither `PYTHONPATH` nor the working directory changes what the launcher imports; an isolated caller goes on directly. Unsandboxed spores start that module without the command in between. Every agent program runs through three processes, each replacing the one before:

1. **Start** (`start` in `sessions/launch.py`, entered via the top-level `launch.py` shim) resolves the runtime's directory once and executes that runtime's own Python on the packaged `launch.py`.
2. **Prepare** checks that it runs isolated in the resolved runtime, reads the launcher file, asks the clock policy, checks the arguments, the home, the programs on `PATH` and the store, and executes the injector with the third stage as its command. Without an injector, and for the remote Codex UI, it executes the third stage directly.
3. **Finish** checks that the runtime, the launcher file, the arguments and the store variable are what they were before the injection, then builds the environment and executes the agent program.

The launcher opens the file's folder first and reads the file through it, so the folder it checked is the one it reads from. It does not check the folders above.

What the injector must not replace travels in the private arguments of the third stage: the caller's process variables, the terminal pair, the paths, and digests of the launcher file and of the launch arguments. Secrets, and the variables under `pass`, travel only in the environment.

For Antigravity, prepare also checks the hooks and the required settings and records the origin assignment; finish hands over to the same origin handshake that the wrapper API below uses. The origin observer accepts the third stage when it runs the `launch.py` of the runtime it names. `SLIMEMOLD_HOOK_PYTHON` tells the startup hook which interpreter the launch was pinned to. The hook moves to it at once, so the registered command can go through a link that deploys move. If that interpreter is gone, or the spore cannot join Callboard, the hook tells the spore to hold. Holds from startup verification include a fixed reason in the injected system message, without exception text or environment values. Prepare refuses a launch without `callboard` on `PATH`, because the spore would never get its role.

A dispatched spore also gets a hint for joining Callboard: `SLIMEMOLD_SPORE_HANDLE` and `SLIMEMOLD_SPORE_SESSION` on Pi, `SLIMEMOLD_CODEX_SPORE_STARTUP=1` on the Codex server. The Pi adapter takes its two out of the environment and joins as that handle before the first turn of the original session, never after a resume, a fork or a reload. A failed join becomes a note to the spore; so does a missing `callboard`. A session without the two hints is left alone. What Codex does with its hint is up to a hook of the installation.

A standing agent on Claude or Pi starts with `--name AGENT`. A dispatched spore starts without a name, and so does Codex, whose command line takes none.

## OpenCode dispatch argument contract

For user configuration and standalone OpenCode starts, see [Agent programs](user/agent-programs.md#opencode) and [OpenCode spores](user/spores-and-levels.md#opencode-spores).

The built-in launcher expects `opencode MODEL EFFORT PROMPT_FILE [--cwd DIR] -- MESSAGE`, validates `MODEL` (`provider/model`), `EFFORT`, regular UTF-8 `PROMPT_FILE` (`O_NOFOLLOW`), optional absolute `--cwd DIR` without `..`, and non-empty NUL-free `MESSAGE`, and executes `opencode --standalone --prompt MESSAGE [DIR]`.

For [OpenCode spores](user/spores-and-levels.md#opencode-spores), the built-in launcher accepts `--session ses_<attempt> --cwd DIR -- STARTUP_PROMPT` after `PROMPT_FILE`. The root session ID must name the same attempt as `spore-<attempt>.md`. Slime Mold runs `opencode --standalone --prompt STARTUP_PROMPT --session ses_<attempt> DIR` in a private tmux session. See [Dispatch snapshots](dispatch-health.md#reading-dispatch-attempts-for-health).

## Fork and side session forms (`plan_launch`)

The stages pass the arguments on unread, and `plan_launch` in `sessions/launcher.py` alone turns them into a command, an identity and join hints. Besides the form that Bellhop uses, which starts a new session, there are three forms for a [forked session](user/day-to-day-operation.md#4-talk-to-a-copy-while-the-original-works-on) and three matching `--side` forms for a [side session](user/day-to-day-operation.md#5-open-a-fresh-session-beside-an-agent) (the same options without `--resume` / `resume` / `--session`, without `--system-prompt-snapshot off` on Claude, with `--name NAME` on Claude and Pi, no `--provider` on Codex, and `SLIMEMOLD_SIDE_SESSION=1` in the pane environment so `slimemold exit` refuses), each with no identity and no join hints:

- **Claude** is chosen by `--resume` right after the harness and takes these arguments in this order and no others:

  ```text
  claude --resume UUID --model MODEL --effort EFFORT --append-system-prompt-file NOTICE --system-prompt-snapshot off -- MESSAGE
  ```

  It executes `claude` itself, not `claude_host`: a person closes a fork, and nothing waits for its exit. `--system-prompt-snapshot off` keeps the notice in every request; with snapshots on, a compaction can lose it. The launcher adds `--fallback-model ""`, because a `fallbackModel` in Claude's settings otherwise sends the conversation to that model after a 404 or repeated 529 answers. Both were tested on Claude Code 2.1.355.

- **Codex** is chosen by `resume` right after the harness and takes these arguments in this order and no others:

  ```text
  codex resume UUID --provider PROVIDER --model MODEL --effort EFFORT --cd CWD --notice-file NOTICE [--dismiss-migration TARGET] -- MESSAGE
  ```

  `CWD` must be an absolute path without traversal. It executes `codex resume` itself, not `codex_host`, with no app-server, no `--remote`, no `slimemold.exit` tool, no `SLIMEMOLD_LAUNCH_*` and no `SLIMEMOLD_SPORE_*` / `SLIMEMOLD_CODEX_SPORE_STARTUP`. The launcher reads `NOTICE` as a regular UTF-8 file (`O_NOFOLLOW`) within `SC_ARG_MAX` and passes its text as `-c developer_instructions=<toml-string>`, together with `--dangerously-bypass-hook-trust` (passed because the normal start of every Codex agent passes it too), `--no-daemon`, `-C CWD`, `-m MODEL`, `-c model_provider=<toml-string>`, `-c model_reasoning_effort=<toml-string>`, `-c check_for_update_on_startup=false`, `-c tui.resume_cwd="current"`, `-c notice.hide_rate_limit_model_nudge=true`, and—when `--dismiss-migration TARGET` is supplied from the home's `models_cache.json`—`-c notice.model_migrations={MODEL = TARGET}`. It does not pass per-invocation folder-trust overrides or hide full-access warnings: folder trust stays in `config.toml` (including any clone roots synced by `[codex].trusted_clone_roots`) and with the person at the terminal. `--` precedes `UUID` and `MESSAGE` so a message starting with `-` is never read as an option. Tested on Codex 0.179.0.

- **Pi** is chosen by `--session` right after the harness and takes these arguments in this order and no others:

  ```text
  pi --session PATH --provider PROVIDER --model MODEL --thinking EFFORT --append-system-prompt NOTICE -- MESSAGE
  ```

  `PATH` must be an absolute `.jsonl` file path without traversal, and `MESSAGE` cannot begin with `@` (Pi parses `@file` arguments even after `--`). The launcher executes `pi` with Slime Mold's Pi extension (`-e adapters/pi.ts`), `--slimemold-exact-model <provider>/<model>`, and `--slimemold-fork-ready <notice>.ready`, with no `SLIMEMOLD_LAUNCH_*` and no `SLIMEMOLD_SPORE_*`. Passing `--provider` and `--model` separately preserves `/` and `:` in model IDs and keeps Pi from falling back to another provider when credentials are missing; `--slimemold-exact-model` tells the extension to compare `pi.getFlag("slimemold-exact-model")` against the resolved `${provider}/${id}` on the process's first `session_start` (whatever the reason, treating a missing model as a mismatch) and exit before the first request if Pi fuzzy-matched an unknown ID or stripped a `:<level>` suffix or `<provider>/` prefix. Once the check passes, the extension writes the Pi PID to `--slimemold-fork-ready`, and `fork start` waits for that marker before counting Pi as running. Tested on Pi 1.11.0.

`slimemold fork start` is the caller. It writes the notice and a private record, then opens a pane that runs `fork_pane.py` (shim to `sessions/fork_pane.py`), which reads the command from the record, reduces the tmux server's environment to the allowed names (setting `CLAUDE_CONFIG_DIR`, `CODEX_HOME` or `PI_CODING_AGENT_DIR` from the record's `home_variable`, defaulting to `CLAUDE_CONFIG_DIR` for earlier Claude records) and executes the launcher. So tmux gets no text of the caller to interpret, and no secret appears in an argument or in the record.

## Codex repository trust internals

Configuration and usage of `[codex].trusted_clone_roots` are in [Agent programs](user/agent-programs.md#codex) and [Configuration files](user/configuration-files.md#launchertoml). Rollback is in [Updating and rolling back](user/updating-and-rolling-back.md#non-rule-rollback-checks).

When a Codex role (`codex`, `codex-server`, `codex-ui`) uses the shared home and `trusted_clone_roots` is non-empty, the launcher scans each existing root for direct non-symlink subdirectories containing `.git` and ensures each resolved clone path has `[projects."<resolved_path>"]` with `trust_level = "trusted"` in `[codex].home / "config.toml"`:

- Existing `[projects."<path>"]` entries are never overwritten or altered; only missing entries are appended.
- When all discovered clones are already present (or no clones or roots exist yet), the launcher returns without writing `config.toml` or creating a lock file.
- When entries must be added, concurrent launches serialize on `.codex-trust.lock` in `[codex].home`, re-read `config.toml` under the lock, and write atomically (`fsync` + publish, preserving existing mode or `0o600` for a new file). First-time creation publishes with atomic `os.link`. Updates to an existing file re-verify stat identity and raw bytes right before `os.replace` and retry up to three times on concurrent changes before failing closed. Because POSIX has no atomic compare-and-replace against unrelated writers that do not take `.codex-trust.lock`, a narrow race window remains between the pre-replace check and `os.replace`.
- A symlinked or unparseable `config.toml` is refused rather than overwritten. If `config.toml` defines `projects` as an inline table (`projects = { ... }`), TOML forbids extending it with `[projects."..."]` sub-tables and the launcher fails asking for a standard `[projects]` table.

<a id="sandbox-dispatched-workers"></a>

## Sandbox spores

User setup, `tools`, path/symlink guards, known limits, custom sandbox commands, and rollback are in [Sandboxes and private projects](user/sandboxes-and-private-projects.md).

The sandbox starts after credential injection and executes the agent program in place, keeping the process identity that startup, readiness and exit checks use. The launcher clears `TMUX` and `TMUX_PANE` and gives each spore a private `TMUX_TMPDIR` in the system's temporary directory for a tmux server of its own. For Claude Code and Pi, the launcher creates a mode `0700` session directory under `projects/` or `sessions/` in the agent program's home, refusing symlinks anywhere in the path, another owner, or an existing non-directory.

### The sandbox with nono

Slime Mold generates a `nono` profile per Claude Code, Codex, Pi or Antigravity spore on macOS and passes it over an anonymous pipe. See [Sandboxes and private projects](user/sandboxes-and-private-projects.md#2-turn-on-the-built-in-nono-sandbox) for setup, limits and rollback, [Secrets](user/secrets.md#sign-in-for-sandboxed-codex-spores) for Codex sign-in, and [Secrets](user/secrets.md#sign-in-for-sandboxed-antigravity-spores) for Antigravity sign-in.

<a id="codex-workers-in-nono"></a>

#### Codex spores in nono

User setup and transcript locations are in [Sandboxes and private projects](user/sandboxes-and-private-projects.md#add-a-codex-spore) and [Secrets](user/secrets.md#sign-in-for-sandboxed-codex-spores).

- Both Codex processes run under `nono`, which confines them and their tools; the launcher sets `sandbox_mode = "danger-full-access"` inside `nono` to turn off Codex's inner sandbox.
- With saved sign-in, `auth.lock` and `auth.json.lock` both live in `codex_auth_dir`. The private home links to `auth.json` and `auth.lock` there. The `auth.json.lock` path follows the resolved `auth.json` path, so spores use the same locks and Codex can atomically replace `auth.json` there on renewal. The locks serialize file updates; the provider can still receive concurrent renewal requests.
- A native probe with Codex 0.179.0 and nono 0.84.0 checked the session link, ordinary resume, and shared locking and renewal with a synthetic sign-in.

<a id="antigravity-workers-in-nono"></a>

#### Antigravity spores in nono

User setup and conversation locations are in [Sandboxes and private projects](user/sandboxes-and-private-projects.md#add-an-antigravity-spore) and [Secrets](user/secrets.md#sign-in-for-sandboxed-antigravity-spores).

- `nono` wraps `agy` in place, keeping the process identity that the origin observer verifies. The launcher sets `HOME` and `ANTIGRAVITY_HOME` to a mode `0700` private directory beside the checkout (`.spore-<attempt>.antigravity`), passes `--no-server`, and passes `--settings` with `"enableTerminalSandbox": false` and `"trustedWorkspaces": ["<checkout>"]`.
- The private home copies configuration from the shared home without symlinks (`.gemini/{AGENTS.md,GEMINI.md}`, `.gemini/config/{hooks.json,AGENTS.md,GEMINI.md,skills,config.json,mcp_config.json,.migrated}`, `.gemini/antigravity-cli/settings.json`, and `.gemini/antigravity-cli/cache/onboarding.json` where present), excluding `agents/` and `projects/` and stripping `slimemold.antigravity_exit_hook` entries from the copied `hooks.json`. Those copied configuration files are write-denied inside `nono`, while `cache/onboarding.json` stays writable as the spore's own cache; the shared Antigravity home and sibling `.spore-*.antigravity` homes cannot be read, written or connected to.
- While running, `attempt_managed_origins.app_home` points at the private home, and `brain/`, `conversations/`, `annotations/` and `conversation_summaries.db` stay there. The shared home and checkout root must reside on the same filesystem. After verified exit, cleanup validates all entries before moving (canonical UUIDs only, owned regular files and directories, no symlinks, hard links, special files or SQLite side files, every UUID requiring its `.db` and refusing existing destinations or recovery files at the destination), moves per UUID in the order `brain/`, `annotations/`, and `conversations/<uuid>.db` last, updates `attempt_managed_origins.app_home` to the shared home, and removes the private home. `conversation_summaries.db` stays private, so readers fall back to `conversations/<uuid>.db`. Any unsafe entry, conflict or replaced sign-in link retains the private home with a reason.
- With saved sign-in, the private home symlinks `antigravity-oauth-token` to `antigravity_auth_dir`. The private link path cannot be unlinked or replaced; `antigravity_auth_dir` itself allows replacing `antigravity-oauth-token` on renewal, matching `codex_auth_dir`. Real OAuth token renewal was not observed in trials.
- Native probes with Antigravity 1.6.2 and 1.6.7 and nono 0.84.0 checked startup, folder trust, a tool turn, boundary refusals, outside message delivery, promotion after close, and two concurrent workers (1.6.2) using a loopback gateway.

## Optional wrappers

Optional wrappers are `fleet-claude`, `fleet-codex`, `fleet-pi`, `fleet-antigravity` and `fleet-opencode` inside the sync config's `wrapper_dir`. Put `--config FILE` before the harness name to use another file.

```sh
#!/bin/sh
exec /path/to/slimemold/current/bin/python -I -m slimemold.launch claude "$@"
```

`fleet-antigravity` must be a Python file because the dispatcher runs it with `bootstrap_python`; name that same file as `launcher_source` in the [Antigravity settings](origin-handoff.md):

```python
#!/usr/bin/env python3
import os, sys

command = ("/path/to/slimemold/current/bin/python", "-I", "-m", "slimemold.launch", "antigravity")
os.execv(command[0], (*command, *sys.argv[1:]))
```

If `current` leads nowhere, the shell wrapper itself exits `126` or `127` before the launcher runs, and no hold is recorded. A hold from before the launcher file is read, or caused by the file itself, is always recorded in the default `~/.local/state/slimemold/launch-holds.log`.

See [Upgrade and rollback](#upgrade-and-rollback) for moving between legacy wrappers and `slimemold launch`.

## Use the launcher core from an installation wrapper

An installation whose wrappers need code of their own can call the parts directly. Slime Mold ships an opt-in Python API alongside the existing launch adapters. Installing it does not change which wrappers Bellhop calls. A wrapper still receives `MODEL EFFORT PROMPT_FILE` and the harness-specific tail from Bellhop. This API is for those managed starts, not interactive launches or Ringleader's separate resume and fork commands.

## Prepare before injecting credentials

Select the Slime Mold virtual environment using the installation's configuration. Resolve the **environment directory** once, then start the wrapper's Python code with that directory's `bin/python -I`. Do not resolve the Python executable itself: its symlink can point outside the environment. Use a regular installed package, with each runtime version in its own directory. The core refuses a non-isolated interpreter or a package outside the resolved runtime.

Call `slimemold.launcher.prepare_launch(harness, args, *, home, runtime_dir=None)` once per wrapper invocation, including once for each Codex leg. Pass `claude`, `codex`, `pi` or `opencode`, the untouched argument list, and the absolute account home, not a harness config home. Capture the configured Bellhop runtime directory before injecting anything. Pass it as an absolute `Path`, or pass `None` if it is not configured. Without it, the core still checks the Unix URI syntax but cannot check directory containment. Supply the directory if the wrapper relies on that check.

The core runs the pinned runtime's `slimemold policy start-check --json` first, with closed stdin, a minimal environment and a 15-second deadline. It only proceeds on a matching allowed reply. `StartHeld` carries `decision`, `reason`, and `exit_code` (`75` paused, `69` unavailable). Report the hold and return that status without injecting credentials or launching a harness. Do not retry via an older launcher after a hold. Invalid launch arguments raise `ValueError`; failures reading files can raise `OSError`. A rejected invocation has no plan to execute.

## Execute the returned plan

The API returns a `LaunchPlan` with these fields:

| Field | What the wrapper uses it for |
| --- | --- |
| `role` | Select the child environment: `claude`, `codex`, `codex-server`, `codex-ui`, `pi`, or `opencode`. |
| `argv` | Execute this exact command. It selects the checked runtime's Python host, installed Pi extension, or OpenCode CLI. |
| `identity_env` | Add this launch's identity or isolation environment (`SLIMEMOLD_LAUNCH_AGENT` and `SLIMEMOLD_LAUNCH_ID` for Claude, Codex and Pi; `OPENCODE_CONFIG_CONTENT` and the `OPENCODE_DISABLE_*` flags for OpenCode), if present, by copying the read-only mapping into the child environment. An empty mapping means the core could not derive an identity; the invocation can still be valid. Omit inherited launch identity in either case. The two Codex legs share the ID from their socket name. The record writer expects Bellhop's eight-hex-digit token; other token lengths accepted by legacy wrappers do not produce launch records. |
| `prompt_file` | The validated prompt path, retained for the wrapper's private handoff. |
| `native_session_id` | The parsed Claude or Pi UUID, or `None`. The original UUID argument stays unchanged in `argv`. |
| `dispatch_handle` | For Pi or Codex server, the `spore-<32 lowercase hex digits>` prompt stem when its grandparent directory is named `spores`; otherwise `None`. Reserve that naming/layout combination for dispatch role files. This is a startup hint, not proof of dispatch ownership. Wrappers with a custom role layout need their own trusted dispatch context. |
| `runtime_dir` | Set `BELLHOP_RUNTIME_DIR` to this resolved directory, or leave it unset if `None`. This is the directory the core used to validate the Codex endpoint. Do not let the injector replace it. |

For a Codex server known to be a permanent launch, a custom wrapper also sets `SLIMEMOLD_CODEX_PERMANENT=1` for the host, separately from `identity_env`. Do not inherit this marker from the caller or set it for a spore or an ambiguous origin. The host strips it before starting the native child.

`slimemold.launch` also sets `PRATFALL_RUN_LOG` to `<clock state>/child-runs/<agent>.<launch ID>.jsonl`, separately from `identity_env`. A custom wrapper that wants one-shot Pratfall runs counted for their session sets the same path from `SLIMEMOLD_LAUNCH_AGENT` and `SLIMEMOLD_LAUNCH_ID` in `identity_env`; for OpenCode, which has neither, it uses the prompt file's stem and a fresh ID of 32 lowercase hex digits. Never pass on the caller's value: the file name decides the owner.

The wrapper owns harness homes, the executable search path, caller terminal metadata, Git identity, credential selection and injection, and any hold log. Build an explicit environment for the child. Set `OPENCODE_CONFIG_DIR`, and `OPENCODE_DB` if you use it, together and only for the `opencode` role. Preserve the account `HOME` and configured `XDG_STATE_HOME` used by the same Bellhop and clock instance through injection; bindings and launch records depend on them. The remote Codex UI gets neither provider nor Git credentials, even when the injector provides both. Don't forward an injected `SLIMEMOLD_PYTHON` override to Pi: the installed extension can find its own pinned interpreter. Use `exec` where possible so the harness inherits the terminal and returns its own exit result.

The Codex UI argv retains the managed wrapper's `--dangerously-bypass-hook-trust` flag. The paired server can run enabled hooks without the usual persisted trust check. Vet the hooks in the managed Codex home before opting in; see [Codex restart isolation](codex-restart.md). The installation must keep the private endpoint directory and any aliases in the socket URI stable through launch. The core compares the resolved endpoint parent with the captured runtime directory but preserves the literal URI. Pinning the Slime Mold runtime or the child environment does not pin filesystem aliases. A wrapper can recheck the resolved endpoint parent before exec; that comparison only describes the path at the instant of the check.

Prompt validation is point-in-time. Claude and Pi reopen the prompt path at startup; only the Codex server receives the already-read text in argv. Use trusted prompt paths and Bellhop-generated Claude relay files, and keep their paths and contents protected through harness use. The relay check validates the argument shape, not the file's contents or provenance.

If injection requires a second process, carry the prepared argv, role and metadata through the wrapper's private handoff. The handoff isn't a Bellhop argument or an entry point for callers. Don't resolve the runtime pointer again, rerun the policy check, or accept replacements for the captured metadata from the injector. Codex server argv contains the developer prompt; do not log that argv or write the plan to a persistent file. The core rejects a Codex server vector that already exceeds the platform argument budget; leave room for the wrapper's own handoff, the adapter's arguments and the final child environment.

<a id="antigravity-worker-wrappers"></a>

## Antigravity spore wrappers

Antigravity uses a separate two-stage API because the injected process must be observed before it execs `agy`. It supports dispatched spore roles and permanent agents (without `--require-origin-ack` or a dispatch origin, writing `.gemini/config/agents/<name>.md`, running `agy --agent <name>`, and passing `permanent_settings` via `agy --settings`), not Slime Mold resume or forks. `slimemold.launch` also calls `require_antigravity_profile` to require the `slimemold.antigravity_exit_hook` events in `hooks.json`; custom wrappers using the two-stage API directly must run that check themselves. It does not establish readiness; the dispatcher still verifies the original conversation, delivery and answer.

A wrapper with code of its own calls `prepare_antigravity` from `slimemold.antigravity_launch` before the injection and `exec_antigravity` after it, both under the resolved runtime's isolated interpreter. `prepare_antigravity` asks the clock policy, checks the arguments and the native home, records the origin assignment and returns an opaque handoff. Its paths are absolute. `app_home` is the canonical, private (0700) native home, separate from the account home. `state_home` is the shared XDG state root, not its `slimemold/clock` descendant. `fleet_root` is the installation's base for `~/<name>` paths in the fleet role text; its last folder name must match `<name>` so the hook can tell the agent which absolute path to use. `HOME` is the native home there, so `exec_antigravity` also puts a link `<name>` to `fleet_root` into it, and `~/<name>/…` works in a shell command as it is written. It leaves whatever is already in that place alone, says so on stderr and starts the agent anyway. If the native home is below `fleet_root`, the link leads back up: a tool told to follow links (`find -L`, `grep -R`, `rg -L`) must not search there. `hooklinesinker` is the absolute executable to query, after its configured ingestion hook runs. `origin_env` is the original caller's environment.

For a supervised launch the injector must execute this vector exactly (one value per placeholder, including empty terminal metadata and a single unsplit message):

```text
<RUNTIME>/bin/python -I -B <SOURCE> --fleet-core-injected antigravity <RUNTIME> <TMUX> <PANE> <ACCOUNT_HOME> <APP_HOME> <XDG_CONFIG_HOME> <XDG_DATA_HOME> <XDG_STATE_HOME> <HANDOFF> MODEL EFFORT ROLE --require-origin-ack -- MESSAGE
```

`<SOURCE>` is the resolved `launcher_source`, or the packaged `slimemold/launch.py` of that runtime. The launcher uses the same vector for every harness. The handoff is for trusted private argv, not a public flag or credential; do not log it, persist it, or let callers replace it.

The installation owns account selection, XDG config/data, PATH, credentials, subscription, Git identity, sandbox and hook provisioning. The core restores the admitted native `HOME` and shared `XDG_STATE_HOME`, drops inherited origin and conversation assignments, and installs the private startup pointer. It carries the original wall deadline and monotonic cap through injection. After acknowledgment it execs `agy --model MODEL --effort EFFORT --prompt-interactive INITIAL` in place. It does not spawn another process for native startup. With no origin assignment no clock receipt is written; if the supervisor selects acknowledgment, the whole assignment and original deadline are required. See [the v1 wire protocol](origin-handoff.md) for the ready, ack and receipt records.

On macOS, `sandbox-exec` cannot be nested inside a profile that denies anything: the inner call fails with `sandbox_apply: Operation not permitted`. With Antigravity 1.6.2's own sandbox on and the CLI also wrapped in an outer profile, its command tool exits 71 before the command starts, so the wrapper, not Antigravity, can be the cause.

With Antigravity 1.6.2, two sessions running at once in one app home, from separate working directories, each kept their own messages and completion, and closing one left the other working. This was observed with a local stand-in model and no tool calls, so it says nothing about sign-in or rate limits with a real subscription. In the same setup, `agy` processes that start within the same second write to one log file and overwrite each other's lines. Routing is unaffected, but startup diagnostics can be lost, so start them at least a second apart when the log matters.

For the built-in launcher, `slimemold integration export antigravity` prints both hook groups. Register the `SessionStart` hook **after** Hooklinesinker ingestion. The default command for a managed installation uses its stable `current` link, even when launching a version by full path. A plain virtual environment uses its resolved Python path. The startup hook re-execs the interpreter pinned at launch.

```sh
/example/runtimes/slimemold/current/bin/python -I -m slimemold.antigravity_hook
```

A stable installation-owned registration shim can exec that vector from a trusted absolute interpreter value supplied by the wrapper. The core preserves the wrapper's filtered environment; it does not choose a runtime from injected metadata or require an installation-specific key. Keep that runtime installed until the launch and hook finish. The hook consumes the first root's slot, requires the matching initial input and unique local Hooklinesinker process/session, publishes the original receipt before exact `callboard join`, and injects the role only after the join is confirmed. It does not send the dispatcher's startup check or write readiness.

Ship the observer that recognizes the installed stage before switching the wrapper. It also recognizes the legacy `-I -S ... --fleet-injected antigravity` stage. Configure `python_image` for the actual injected Python executable image (not just the outer adapter), and `native_image` if the `agy` PATH entry execs another image. Older observers only recognize the legacy stage; restore the legacy wrapper, hook, and observer pins before rolling back to one.

## Upgrade and rollback

For rolling back `slimemold launch` itself, see [Updating and rolling back](user/updating-and-rolling-back.md#non-rule-rollback-checks).

Install the runtime with the core first; leave the existing wrappers selected. Switching wrappers is a separate change. A replacement wrapper should be able to use the retained legacy wrapper when a selected older runtime lacks the API, before any check or injection by the new path. It must not fall back on a failed check, an invalid invocation or an arbitrary import error. For a planned rollback, restore the wrappers first, then move the runtime pointer. Keep a runtime version on disk while any session or in-flight launch still uses it.

For an isolated consumer replay on macOS, run `just check-dist` and then:

```sh
uv run --locked python tests/fixtures/replay_launcher.py dist/slimemold-$(uv version --short)-py3-none-any.whl
uv run --locked python tests/fixtures/replay_launcher.py dist/slimemold-$(uv version --short).tar.gz
```

For the installed Antigravity spore and hook:

```sh
uv run --locked python tests/fixtures/replay_antigravity.py dist/slimemold-$(uv version --short)-py3-none-any.whl
uv run --locked python tests/fixtures/replay_antigravity.py dist/slimemold-$(uv version --short).tar.gz
```

The replays use temporary runtimes, a synthetic policy result and injector, and fake harness binaries. The [Antigravity consumer](../tests/fixtures/antigravity_consumer.py) builds the private argv itself. Its replay checks that the observer matches that argv, checks the original role, exact claim and receipt, and fails closed on replay, a replacement root, a non-isolated hook, a bad ack and a policy hold. It does not activate a wrapper, read the live policy or load real credentials. For actual native CLI evidence, use a fresh, isolated installation fixture with the same loopback and network-isolation prerequisites as [the paired QA](origin-handoff.md#disposable-qa). Neither replay is the upgrade matrix for a replacement installation wrapper.
