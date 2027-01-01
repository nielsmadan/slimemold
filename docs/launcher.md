# How the launcher works

`slimemold launch` is the launcher an installation should use. See
[Commands](user/commands.md#launch) and
[Configuration files](user/configuration-files.md#launchertoml) for its options, keys and exits. The command replaces itself with
`python -I -m slimemold.launch`, run by its own interpreter, so that neither `PYTHONPATH` nor
the working directory changes what the launcher imports; a caller that is isolated already goes on
directly. Unsandboxed workers start that module without the command in between. The
launcher runs in three processes, each
replacing the one before, and the code is the same for every harness:

1. **Start** (`start` in `sessions/launch.py`, entered via the top-level `launch.py` shim) resolves the runtime's directory once and executes that
   runtime's own Python on the packaged `launch.py`.
2. **Prepare** checks that it runs isolated in the resolved runtime, reads the launcher file, asks
   the clock policy, checks the arguments, the home, the programs on `PATH` and the store, and executes the injector with
   the third stage as its command. Without an injector, and for the remote Codex UI, it executes
   the third stage directly.
3. **Finish** checks that the runtime, the launcher file, the arguments and the store variable are
   what they were before the injection, then builds the environment and executes the harness.

The launcher opens the file's folder first and reads the file through it, so the folder it checked is
the one it reads from. It does not check the folders above.

What the injector must not replace travels in the private arguments of the third stage: the
caller's process variables, the terminal pair, the paths, and digests of the launcher file and of
the launch arguments. Secrets, and the variables under `pass`, travel only in the environment.

For Antigravity, prepare also checks the hooks and the required settings and records the origin
assignment; finish hands over to the same origin handshake that the wrapper API below uses. The
origin observer accepts the third stage when it runs the `launch.py` of the runtime it names.
`SLIMEMOLD_HOOK_PYTHON` tells the startup hook which interpreter the launch was pinned to. The
hook moves to it at once, so the registered command can go through a link that deploys move. If
that interpreter is gone, or the worker cannot join Callboard, the hook tells the worker to hold.
Holds from startup verification include a fixed reason in the injected system message, without
exception text or environment values. Prepare refuses a launch without `callboard` on `PATH`, because the worker would never get its role.

A dispatched worker also gets a hint for joining Callboard: `SLIMEMOLD_SPORE_HANDLE` and
`SLIMEMOLD_SPORE_SESSION` on Pi, `SLIMEMOLD_CODEX_SPORE_STARTUP=1` on the Codex server. The Pi
adapter takes its two out of the environment and joins as that handle before the first turn of
the original session, never after a resume, a fork or a reload. A failed join becomes a note to
the worker. So does a missing `callboard`. A session without the two hints is left alone. What Codex does
with its hint is up to a hook of the installation.

A standing agent on Claude or Pi starts with `--name AGENT`, so its session shows the agent's name
in the terminal and in session lists. A dispatched worker starts without a name, and so does
Codex, whose command line takes none.

- **OpenCode** starts in standalone mode and takes these arguments in this order:

  ```text
  opencode MODEL EFFORT PROMPT_FILE [--cwd DIR] -- MESSAGE
  ```

  `MODEL` is a `provider/model` string (printable, non-empty halves, no whitespace, `#`, NUL, or
  leading `-`). `EFFORT` is a printable non-empty token without whitespace, `#`, NUL, or leading
  `-`; `none` selects `MODEL` verbatim and any other value selects `MODEL#EFFORT`. `PROMPT_FILE`
  must be an absolute path to an existing regular UTF-8 file (`O_NOFOLLOW`), optional `--cwd DIR`
  must be an absolute path without `..` traversal, and `MESSAGE` must be non-empty without NUL
  bytes. The launcher executes `opencode --standalone --prompt MESSAGE [DIR]`, leaving permission
  policy to the installation's OpenCode configuration, and sets
  `OPENCODE_CONFIG_DIR` from `[opencode].home` alongside `OPENCODE_CONFIG_CONTENT`
  (`{"model": ..., "instructions": [PROMPT_FILE]}`), `OPENCODE_DISABLE_CLAUDE_CODE=1`,
  `OPENCODE_DISABLE_EXTERNAL_SKILLS=1`, and `OPENCODE_DISABLE_AUTOUPDATE=1` in the child
  environment (overriding `[opencode.env]`). `OPENCODE_CONFIG_CONTENT` and `OPENCODE_CONFIG_DIR`
  are reserved and cannot be set in the launcher file; installations can set `OPENCODE_DB` under
  `[opencode.env]` to isolate the session database from personal configuration while keeping `HOME`
  and `XDG_*` intact. Only an OpenCode launch gets `OPENCODE_CONFIG_DIR` and `[opencode.env]`, so
  an `opencode` command run inside another harness sees neither the configured directory nor its
  database.

  For [OpenCode workers](user/spores-and-levels.md#opencode-workers), the built-in launcher takes
  `--session ses_<attempt> --cwd DIR -- STARTUP_PROMPT` after `PROMPT_FILE`. The root session ID
  must name the same attempt as `spore-<attempt>.md`. Slime Mold runs
  `opencode --standalone --prompt STARTUP_PROMPT --session ses_<attempt> DIR` in a private tmux
  session. See [Dispatch snapshots](dispatch-health.md#reading-dispatch-attempts-for-health).

The stages pass the arguments on unread, and `plan_launch` in `sessions/launcher.py` alone turns them into
a command, an identity and join hints. Besides the form that Bellhop uses, which starts a new
session, there are three forms for a [forked session](user/day-to-day-operation.md#4-talk-to-a-copy-while-the-original-works-on) and three matching
`--side` forms for a [side session](user/day-to-day-operation.md#5-open-a-fresh-session-beside-an-agent) (the same
options without `--resume` / `resume` / `--session`, without `--system-prompt-snapshot off` on
Claude, with `--name NAME` on Claude and Pi, no `--provider` on Codex, and
`SLIMEMOLD_SIDE_SESSION=1` in the pane environment so `slimemold exit` refuses), each with no
identity and no join hints:

- **Claude** is chosen by `--resume` right after the harness and takes these arguments in this order
  and no others:

  ```text
  claude --resume UUID --model MODEL --effort EFFORT --append-system-prompt-file NOTICE --system-prompt-snapshot off -- MESSAGE
  ```

  It executes `claude` itself, not `claude_host`: a person closes a fork, and nothing waits for its
  exit. `--system-prompt-snapshot off` keeps the notice in every request; with snapshots on, a
  compaction can lose it. The launcher adds `--fallback-model ""`, because a `fallbackModel` in
  Claude's settings otherwise sends the conversation to that model after a 404 or repeated 529
  answers. Both were tested on Claude Code 2.1.355.

- **Codex** is chosen by `resume` right after the harness and takes these arguments in this order
  and no others:

  ```text
  codex resume UUID --provider PROVIDER --model MODEL --effort EFFORT --cd CWD --notice-file NOTICE [--dismiss-migration TARGET] -- MESSAGE
  ```

  `CWD` must be an absolute path without traversal. It executes `codex resume` itself, not
  `codex_host`, with no app-server, no `--remote`, no `slimemold.exit` tool, no
  `SLIMEMOLD_LAUNCH_*` and no `SLIMEMOLD_SPORE_*` / `SLIMEMOLD_CODEX_SPORE_STARTUP`. The launcher
  reads `NOTICE` as a regular UTF-8 file (`O_NOFOLLOW`) within `SC_ARG_MAX` and passes its text as
  `-c developer_instructions=<toml-string>`, together with `--dangerously-bypass-hook-trust` (passed
  because the normal start of every Codex agent passes it too), `--no-daemon`, `-C CWD`,
  `-m MODEL`, `-c model_provider=<toml-string>`, `-c model_reasoning_effort=<toml-string>`,
  `-c check_for_update_on_startup=false`, `-c tui.resume_cwd="current"`,
  `-c notice.hide_rate_limit_model_nudge=true`, and—when `--dismiss-migration TARGET` is supplied
  from the home's `models_cache.json`—`-c notice.model_migrations={MODEL = TARGET}`. It does not
  pass per-invocation folder-trust overrides or hide full-access warnings: folder trust stays in
  `config.toml` (including any clone roots synced by `[codex].trusted_clone_roots`) and with the
  person at the terminal. `--` precedes `UUID` and `MESSAGE` so a message
  starting with `-` is never read as an option. Tested on Codex 0.179.0.

- **Pi** is chosen by `--session` right after the harness and takes these arguments in this order
  and no others:

  ```text
  pi --session PATH --provider PROVIDER --model MODEL --thinking EFFORT --append-system-prompt NOTICE -- MESSAGE
  ```

  `PATH` must be an absolute `.jsonl` file path without traversal, and `MESSAGE` cannot begin with
  `@` (Pi parses `@file` arguments even after `--`). The launcher executes `pi` with Slime Mold's Pi
  extension (`-e adapters/pi.ts`), `--slimemold-exact-model <provider>/<model>`, and
  `--slimemold-fork-ready <notice>.ready`, with no `SLIMEMOLD_LAUNCH_*` and no `SLIMEMOLD_SPORE_*`.
  Passing `--provider` and `--model` separately preserves `/` and `:` in model IDs and keeps Pi from
  falling back to another provider when credentials are missing; `--slimemold-exact-model` tells the
  extension to compare `pi.getFlag("slimemold-exact-model")` against the resolved
  `${provider}/${id}` on the process's first `session_start` (whatever the reason, treating a missing
  model as a mismatch) and exit before the first request if Pi fuzzy-matched an unknown ID or
  stripped a `:<level>` suffix or `<provider>/` prefix. Once the check passes, the extension writes
  the Pi PID to `--slimemold-fork-ready`, and `fork start` waits for that marker before counting Pi
  as running. Tested on Pi 1.11.0.

`slimemold fork start` is the caller. It writes the notice and a private record, then opens a pane
that runs `fork_pane.py` (shim to `sessions/fork_pane.py`), which reads the command from the record, reduces the tmux server's
environment to the allowed names (setting `CLAUDE_CONFIG_DIR`, `CODEX_HOME` or
`PI_CODING_AGENT_DIR` from the record's `home_variable`, defaulting to `CLAUDE_CONFIG_DIR` for
earlier Claude records) and executes the launcher. So tmux gets no text of the caller to interpret,
and no secret appears in an argument or in the record.

## Codex repository trust

Codex keys a Git worktree's folder trust to its main clone's `[projects."<clone_root>"]` table in
`CODEX_HOME/config.toml`. To start unattended Codex sessions in worktrees without a folder-trust
prompt, set `trusted_clone_roots` under `[codex]` in `launcher.toml`:

```toml
[codex]
home = "~/example/homes/codex"
trusted_clone_roots = ["~/example/repos"]
```

Each entry must be an absolute path or start with `~/` (expanded against the account's home), with
no `..` components. `trusted_clone_roots` is accepted only under `[codex]` and defaults to empty.

When a Codex role (`codex`, `codex-server`, `codex-ui`) uses the shared home and `trusted_clone_roots`
is non-empty, the launcher scans each existing root for direct non-symlink subdirectories containing
`.git`. It ensures each resolved clone path has a `[projects."<resolved_path>"]` entry with
`trust_level = "trusted"` in `[codex].home / "config.toml"`.

- Existing `[projects."<path>"]` entries are never overwritten or altered, even if set to
  `"untrusted"` or carrying additional keys; only missing entries are appended.
- When all discovered clones are already present in `config.toml` (or no clones or root directories
  exist yet), the launcher returns without writing `config.toml` or creating a lock file.
- When entries must be added, concurrent launches serialize on a sidecar lock file
  (`.codex-trust.lock` in `[codex].home`), re-read `config.toml` under the lock, and write
  atomically (`fsync` + publish, preserving existing file mode or `0o600` for a new file).
  First-time creation publishes with atomic `os.link` so it never clobbers a `config.toml`
  created concurrently; updates to an existing file re-verify its stat identity and raw bytes
  right before `os.replace` and retry up to three times on concurrent changes before failing
  closed. Because POSIX has no atomic compare-and-replace against unrelated writers that do not
  take `.codex-trust.lock`, a narrow race window still remains between the pre-replace check and
  `os.replace`.
- A symlinked or unparseable `config.toml` is refused rather than overwritten. If `config.toml`
  defines `projects` as an inline table (`projects = { ... }`), TOML forbids extending it with
  `[projects."..."]` sub-tables and the launcher fails with a diagnostic asking for a standard
  `[projects]` table.

Removing `trusted_clone_roots` from `launcher.toml` stops future writes by the launcher, but does
not revoke existing `[projects.*]` trust entries already written to `config.toml`. When rolling
back to a Slime Mold build that predates `trusted_clone_roots`, remove `trusted_clone_roots` from
`launcher.toml` first: an older build rejects unknown keys.

## Sandbox dispatched workers

The launcher's optional sandbox table selects worker profiles by the names in
`spores/profiles.toml`. In the sync configuration, set `launcher_file` if you keep the launcher's
file outside its default path. Dispatched workers on the selected profiles start through the
managed launcher in Slime Mold's installed runtime. Other profiles and standing agents start as they
do without this table.

```toml
[spore_sandbox]
root = "~/example/worker-checkouts"

[spore_sandbox.nono]
program = "/opt/example/bin/nono"
tools = ["npm", "browser"]

[spore_sandbox.profiles]
claude-small = "nono"
pi-other = ["/opt/example/bin/confine", "--workdir", "{workdir}", "--allow", "{session_dir}", "--"]

[spore_sandbox.repositories]
widgets = "https://git.example.test/team/widgets.git"
```

A profile names either `"nono"`, [the sandbox that comes with Slime Mold](#the-sandbox-with-nono),
or a list with [any other sandbox command](#another-sandbox-command).

Create the checkout root with mode 0700, owned by the account dispatching workers, outside
`/tmp` and `$TMPDIR`. The `--project` passed to `slimemold dispatch` selects the repository entry,
which must exist for each sandboxed dispatch. Give the project's Git URL or the absolute path of
a local clone with an `origin` remote. Slime Mold can use the local clone's objects while making
an independent clone at that remote's default HEAD. Git uses the dispatching account's Git
configuration for checking the origin at cleanup. The clone uses it too, unless a worker's
model trains on requests and the project is open source.
In that case Slime Mold first checks that the repository is public and then clones the
repository without the account's and the system's Git configuration, so that no rewrite
rule can lead to another repository.

Before a start, Slime Mold clones that origin in full into `spore-<attempt>` under the checkout
root. The worker starts at the origin's default HEAD and its role tells it to use the assigned
clone.

A clone or sandbox startup failure stops the launch. The `spore start` result reports the failure.
After a verified exit, `spore close` and `spore retire` report the checkout as `removed` or
`retained`. When `spore close` returns before the worker ends, each applied clock tick
(`slimemold tick --apply`) runs the same checkout cleanup automatically for finished, accepted
attempts once all pinned processes are gone, leaving refused folders in place and logging each
refusal once. Because verification clones the origin in the clock's child environment (without extra
credentials), a private origin that the account's Git configuration cannot read fails the clone,
is reported once as `retained` after three ticks while keeping the folder, and can be removed
afterwards with `spore close` from a session with access. Cleanup checks the recorded folder's identity and verifies that the origin still has
the history referenced by HEAD and every local ref, including branches, tags, custom refs and
saved stashes. A pull request's head ref on the origin can supply that history after a squash merge
and branch deletion. Cleanup preserves staged, modified and untracked work and keeps the checkout
during a Git operation in progress.
Repository-ignored files are disposable. Close also treats old branch reflog entries as
disposable after acceptance. Retirement checks those entries for unpublished work. A checkout
stays in place if exit, its contents or the required history on the origin cannot be verified.

The sandbox starts after credential injection and becomes the harness in place. That keeps the
process identity that startup, readiness and exit checks use. The launcher clears `TMUX` and
`TMUX_PANE` and gives each worker a private `TMUX_TMPDIR` in the system's temporary directory for a
tmux server of its own.

With `nono` or `{session_dir}` in a list, a Claude Code or Pi worker gets its own session directory
under `projects/` or `sessions/`, respectively, in its harness home. Slime Mold creates it with
mode `0700` (accepting an existing directory owned by the same user) and refuses a path containing a
symlink anywhere in it, another owner, or an existing non-directory. For Claude Code it refuses a
checkout path longer than 200 characters (shorten `spore_sandbox.root`), because Claude Code
shortens longer project directory names with a hash. [Codex workers in `nono`](#codex-workers-in-nono)
get a private home with their own session directory.

### The sandbox with nono

Slime Mold writes a profile for [nono](https://nono.sh) for each Claude Code, Codex or Pi worker on
macOS. It refuses Antigravity and OpenCode profiles. It was tried with nono 0.84.0.

1. Install nono and name the program itself as `program`. A version manager's shim is refused,
   because it would run before the sandbox and could read files in the clone. With mise,
   `mise which nono` prints the right path.
2. Give the launcher file a `[claude]`, `[codex]` or `[pi]` table for each harness your workers use,
   with the same `home` as under `[homes]` in the sync configuration.
3. Name the `tools` your workers use.
4. Name `"nono"` for each worker profile that shall run in it. A profile that is not named here
   starts without a sandbox.
5. Set up the sign-in, as described below. Name under `deny_read` where the key of your secrets
   store lies, and the saved logins of your other tools: workers can read them otherwise.
6. Run `slimemold sync`. It checks the file, that each profile you named for nono exists in
   `spores/profiles.toml`, and that nono can confine its harness. Programs and folders are checked at
   each start, before the clone, and a refusal names the reason.

```toml
[spore_sandbox.nono]
program = "/opt/example/bin/nono"
tools = ["cargo", "npm", "browser"]
write = ["~/example/notes"]
read_protected = ["~/.npmrc"]
deny_read = ["~/Library/Application Support/sops", "~/.config/sops", "~/example/keys"]

[spore_sandbox.nono.env]
EXAMPLE_SANDBOX = "1"

[spore_sandbox.profiles]
claude-small = "nono"
pi-small = { sandbox = "nono", secrets = ["GH_TOKEN"], save_login = true }

[pi]
home = "~/.pi/agent"
optional_secrets = ["GH_TOKEN", "EXAMPLE_KEY"]
```

**`tools`** opens the folders in which a tool keeps downloads and its own state:

| Name | Folders |
|---|---|
| `cargo` | `registry`, `git` and `advisory-dbs` in `~/.cargo` |
| `npm` | `~/.npm`, `~/Library/Caches/node-gyp` |
| `pnpm` | `store` and `package-manager-store` in `~/Library/pnpm`, `~/Library/Caches/pnpm` |
| `swift` | `~/Library/Caches/org.swift.swiftpm` |
| `mise` | `~/.local/state/mise`, `~/Library/Caches/mise` |
| `gh` | `~/.local/state/gh`, `~/.cache/gh` |
| `uv` | `~/.cache/uv` |
| `browser` | none: see below |
| `caches` | all of `~/.cache` and `~/Library/Caches`, for tools without a name here |

Where a tool lets a variable move its folder, such as `CARGO_HOME`, `npm_config_cache`, `PNPM_HOME`,
`UV_CACHE_DIR`, `MISE_CACHE_DIR` or the XDG ones, Slime Mold follows it if the worker gets that
variable. Set it under `[env]` or `[spore_sandbox.nono.env]`: apart from the XDG ones, a dispatched
worker does not inherit it from the session that dispatches it, even if `pass` names it. A folder that does not exist yet is
created at the start, since the tool could not create it from inside.

macOS starts no sandbox inside another, so two tools have to leave their own off:

- `browser` is for [agent-browser](https://github.com/vercel-labs/agent-browser) with the Chrome it
  installs. Slime Mold opens what headless Chrome needs from macOS, sets
  `AGENT_BROWSER_ARGS=--no-sandbox`, and gives each worker a folder of its own under `/tmp` as
  `AGENT_BROWSER_SOCKET_DIR`. To change either, set it under
  `[spore_sandbox.nono.env]`; the socket folder must not lie in one named `agent-browser`.
  `~/.agent-browser` stays read-only, so install the browser outside. The worker's role tells it to
  name a path for each file it saves.
- With `swift`, the worker's role tells it to pass `--disable-sandbox` to `swift build`,
  `swift package`, `swift run` and `swift test`. SwiftPM's settings stay read-only.

The other keys:

- `write`: existing folders of your own that these workers may write to besides.
- `read_protected`: files that nono protects by default and these workers may read. One that does not
  exist is left out. One that workers could replace is refused. The shell's startup files are
  protected, because they often hold secrets. Commands run without them, and `PATH` comes from the
  launcher.
- `deny_read`: files and folders that these workers can neither read nor write, nor connect to a
  socket there. Links that lead there do not help a worker, and it cannot make a hard link to such a
  file. Only a hard link that exists already stays open. A path that does not exist yet is closed
  too, in case it comes later. A worker cannot list a closed folder, but can see whether a name it
  knows exists, and its size. The injector's `store` and `forbidden_stores` are always closed. Where
  the store's key lies depends on your tool, so name that yourself. A path that a worker needs is
  refused, such as one that holds its clone, its sessions, a folder it may write to, or a program
  folder.
- `codex_auth_dir` names an optional directory for a worker-only saved sign-in. See
  [sign-in for sandboxed Codex workers](user/secrets.md#sign-in-for-sandboxed-codex-workers).
- `env`: fixed values for these workers. Never a secret, since they stand in the arguments of the
  start.
- `secrets`: which of the harness's `required_secrets` and `optional_secrets` the workers of this
  profile get. **Name them, and only those the work needs:** without this key a worker gets all of
  them. `[]` gives none. The list has to include each required one, and `slimemold sync` refuses a
  name that the harness does not list. The launcher removes the others before it becomes nono. Of
  what else the injector sets, only variables under `pass` and those that start with `LC_` get
  through. This keeps them out of the worker's environment, not out of its reach: see the known
  limits.
- `save_login` lets a Pi worker write `auth.json` to save a refreshed login. It is off by default.
  **Give it only to workers you trust like an agent outside the sandbox.** Pi runs a key in that file
  that starts with `!` as a command, so a worker can place one that your next Pi session outside runs.

**Sign-in.** Pi reads its `auth.json`. For Codex, see
[sign-in for sandboxed Codex workers](user/secrets.md#sign-in-for-sandboxed-codex-workers). nono
closes the macOS keychain, where Claude Code and Git usually keep their logins, and the SSH keys.
Give Claude Code the token that `claude setup-token` prints, and Git a token through `gh`. A
dispatched worker gets secrets from the [injector](launcher.example.toml).

```toml
[injector]
command = ["/bin/sh", "/opt/example/bin/with-secrets"]

[claude]
home = "~/.claude"
required_secrets = ["CLAUDE_CODE_OAUTH_TOKEN"]
optional_secrets = ["GH_TOKEN"]

[spore_sandbox.nono.env]
GIT_CONFIG_GLOBAL = "~/example/worker-gitconfig"
GH_CONFIG_DIR = "~/example/worker-gh"
```

`with-secrets` sets the variables, for example from a password manager, and ends with `exec "$@"`.
`GH_CONFIG_DIR` is a folder without a login, which need not exist: once `deny_read` closes the folder
of your own login (`~/.config/gh`), `gh` stops with an error if it still looks there, even with a token.
The Git configuration for workers takes over your own and names `gh` for HTTPS. An origin with an SSH
address can be cloned, but the worker cannot push to it.

```ini
[include]
	path = ~/.gitconfig
[credential "https://github.com"]
	helper = !gh auth git-credential
```

**What a worker may do:**

- It reads everything except what nono protects (`nono profile groups deny_credentials`
  lists the credentials), what `deny_read` and the injector's stores name, and the folders of
  Docker, Colima, Lima, OrbStack, Rancher Desktop and Podman. It uses the network.
- It clones whole folders only within the places it may write to. Elsewhere most tools copy file by file.
- It writes in its clone, its own session directory, temporary files, and the folders under `tools`
  and `write`.
- It also writes in the state that commands inside it need: `slimemold`, `bellhop` and
  `hooklinesinker` under `XDG_STATE_HOME`, `callboard` under `XDG_DATA_HOME`, each if it exists, and
  Bellhop's runtime folder.
- Claude Code also writes `<pid>.json` and `<pid>.<hash>.key` in `sessions/` of its home, and sets that
  folder's mode. By these files others find a running session: without them Bellhop cannot deliver a
  message to it. A link, a folder or another name is refused there, because Claude Code outside would
  write through a link. For the same reason the worker cannot remove these files when it ends. The next
  Claude Code that starts outside clears them. `sessions/` itself must not be a link. What a worker could
  do to other sessions there stands under the known limits.
- Pi also takes its lock files. For Claude Code and Pi, the rest of the harness home stays read-only,
  so workers cannot save Claude Code's prompt history and answers to one-time questions or Pi's list
  of models. Answer such questions once outside. So that a new clone
  does not stop at Claude Code's folder trust prompt, Slime Mold sets `CLAUDE_CODE_SANDBOXED=1`,
  which Anthropic does not document and may change.
- It cannot connect to the default tmux servers, Bellhop's tmux sockets, the
  sockets of agent-browser in its default folders, or those of the container engines above. What it did through them would happen outside.

**What keeps the next worker's profile intact.** Each start has to open the folders you named. So no
worker can move or remove a granted folder or one above it, or put a link in its place. A folder
under `write` or `tools`, `TMPDIR` and Bellhop's runtime folder are refused if a link leads to them,
except for the system's own, such as `/tmp`. These folders and the state folders are also refused if
one:

- contains or lies in the checkout root, a harness home, the settings of Slime Mold, Bellhop or nono,
  nono's state, the agent definitions, the wrapper folder, or Slime Mold's runtime and its Python;
- contains the launcher file, the nono program, the injector, the secrets store, or a folder from
  `path_first` or `path_last`.

For `write` and `tools` this also holds for a container engine's folder, `~/.agent-browser`, the
folders of the tmux and Bellhop sockets and `/var/run`, and for a folder that contains the harness
program or a folder on the `PATH` of the start. Slime Mold cannot know every program you run
outside. Do not list a folder that holds one.

The profile never lies on disk. The launcher writes it into a pipe right before it becomes nono,
which reads it from there. A pipe has no name, so another worker cannot open or change it.

**Known limits:**

- **Workers share Slime Mold's state, and the dispatch store is part of it.** A worker could change
  the brief or the profile of a task that has not started, and a changed profile can mean a start
  without a sandbox. This sandbox holds back mistakes and ordinary misbehaviour. It does not contain
  a worker that sets out to attack the installation.
- Workers also share the temporary folders and the folders under `tools`, and can change each other's
  files there. **Your own sessions outside use the same caches, so code that a worker changed there can
  run outside:** packages of every tool, what `npx` keeps in `~/.npm`, and the pnpm versions in
  `package-manager-store`. mise keeps the list of trusted configurations in its state. Name only the
  tools your workers need.
- A browser that agent-browser runs outside can still be controlled through Chrome's debugging port:
  Chrome writes its number into the shared temporary folder, and workers can connect to the ports of
  this machine. If `XDG_RUNTIME_DIR` points into a folder that workers can write to, they can also
  rename agent-browser's folder there and reach its socket.
- A worker could create or change session files in Claude Code's `sessions/` for any process number, not
  only its own. Messages to another session could then go to the wrong one or nowhere. Through the
  folder's mode it could also shut other sessions out for a while.
- `/bin/ps` runs outside the sandbox, because commands inside read the process list and macOS does
  not start it in a sandbox. It can show the environment of other processes of the same user, and with
  it secrets that `secrets` withholds from this worker.
- A worker can read and run the injector. The store is closed to it, but an injector that takes its
  secrets from elsewhere, such as a file of its own or a running password manager, can still give it
  all of them. Name such files under `deny_read`, and the folder of the store's key. SOPS with
  age looks in `~/Library/Application Support/sops`, or in `sops` under `XDG_CONFIG_HOME` if that is
  set.
- A file under `deny_read` stays open through a hard link that already exists elsewhere.
- A Codex daemon's socket under `/tmp` stays reachable, and the daemon can run turns outside.
- A tmux server whose socket lies elsewhere (`tmux -S`, `TMUX_TMPDIR`), such as another worker's own,
  stays reachable too.
- A container engine whose folder you moved (`COLIMA_HOME`, `LIMA_HOME`) is known only by the names of
  its sockets. Its keys stay readable.

**Rollback.** To switch to a build without built-in `nono` support, follow these steps in order.
For builds that support `nono` for Claude Code and Pi only, see
[rolling back past Codex support](user/updating-and-rolling-back.md#rolling-back-past-codex-worker-sandbox-support).

1. Give each profile that names `"nono"` a list with [another sandbox command](#another-sandbox-command).
   **Do not just delete its entry: a profile without one starts without a sandbox, in the older version
   and in this one.** If you have no other sandbox command, first stop dispatching to that profile and
   let its waiting tasks and jobs finish, then delete the entry. `secrets`, `deny_read` and the other
   settings for nono do not apply to a list command: its workers get all secrets of their harness.
2. Remove `[spore_sandbox.nono]` and `[spore_sandbox.nono.env]`.
3. Switch to the older version.

#### Codex workers in nono

Select `"nono"` for the worker profile in `[spore_sandbox.profiles]` and set `[codex].home` to match
`[homes].codex` in the sync configuration. The app-server and remote terminal share a private
mode `0700` `CODEX_HOME` beside the checkout. The launcher pins SQLite there and links the ordinary
home's `config.toml`, `AGENTS.md`, `hooks.json` and `skills` read-only where present. It trusts the
assigned checkout for that launch. `nono` confines both processes and their tools, so the launcher
sets `sandbox_mode = "danger-full-access"` inside `nono` to turn off Codex's inner sandbox.

When the shared `skills` directory exists, install or update its bundled skills from a regular
Codex session.

Active worker transcripts are one level deeper than ordinary sessions, at
`sessions/worker-<attempt>/YYYY/MM/DD/rollout-….jsonl` in the shared Codex home. The attempt ID
is 32 lowercase hexadecimal characters. Archived transcripts go under
`archived_sessions/worker-<attempt>/` in the same home. Both folders stay after cleanup.

The private home links to those folders. Point programs that read Codex histories at the shared
home, where both folders are real directories. The native picker uses dated directories for
ordinary sessions. The worker's `session_index.jsonl` stays private, so history readers that
use the first question as a fallback show it as the worker session's title.

With saved sign-in, `auth.lock` and `auth.json.lock` both live in `codex_auth_dir`. The private home
links to `auth.json` and `auth.lock` there. The `auth.json.lock` path follows the resolved `auth.json`
path, so workers use the same locks and Codex can atomically replace `auth.json` there on renewal.
The locks serialize file updates. The provider can receive concurrent renewal requests.
Only the app-server receives injected secrets. See
[the Codex sign-in options](user/secrets.md#sign-in-for-sandboxed-codex-workers).

A native probe with Codex 0.179.0 and nono 0.84.0 checked the session link, ordinary resume, and
shared locking and renewal with a synthetic sign-in.

### Another sandbox command

A sandbox command must start with an absolute program and contain a separate
`{workdir}` word among the arguments after the program, which Slime Mold replaces with the
absolute checkout path. For Claude Code and Pi only, an optional `{session_dir}` word is replaced
with the worker's own per-checkout session directory. Unknown placeholders of the form `{word}` in a
sandbox command are refused when reading `launcher.toml`. Without `{session_dir}`, Slime Mold
leaves the command and session folders untouched.

When upgrading to `{session_dir}`, install the Slime Mold build that supports it before adding
`{session_dir}` to `launcher.toml`. When rolling back to an older Slime Mold, remove
`{session_dir}` from `launcher.toml` first: an older build does not expand it and passes the
literal `{session_dir}` word to the sandbox program.

When a sandbox makes Claude Code's settings read-only, a sandboxed Claude Code worker starting in
a fresh clone stops at the folder trust prompt. An installation can pass `CLAUDE_CODE_SANDBOXED=1`
in the sandbox command (for example through `/usr/bin/env CLAUDE_CODE_SANDBOXED=1` or the sandbox
wrapper's environment flag) to avoid that prompt; note that `CLAUDE_CODE_SANDBOXED` is
undocumented by Anthropic and may change without notice.

Slime Mold appends the harness command after the listed arguments. The sandbox command must execute
the harness in place. Both Codex legs run in the sandbox. Configure the policy to allow the harness, session tools and their child processes
to use the installation's state, messaging sockets, temporary files, harness home and
`/dev/null`. The policy also needs to permit process listing for worker commands that verify
their own ancestry. Refuse connections to the dispatch terminal's tmux socket, other tmux
servers outside the sandbox, and any socket through which an outside process can run commands
on the worker's behalf.

## Optional wrappers

Optional wrappers are `fleet-claude`, `fleet-codex`, `fleet-pi`, `fleet-antigravity` and
`fleet-opencode` inside the sync config's `wrapper_dir`. Put `--config FILE` before the harness
name to use another file.

```sh
#!/bin/sh
exec /path/to/slimemold/current/bin/python -I -m slimemold.launch claude "$@"
```

`fleet-antigravity` must be a Python file because the dispatcher runs it with `bootstrap_python`;
name that same file as `launcher_source` in the [Antigravity settings](origin-handoff.md):

```python
#!/usr/bin/env python3
import os, sys

command = ("/path/to/slimemold/current/bin/python", "-I", "-m", "slimemold.launch", "antigravity")
os.execv(command[0], (*command, *sys.argv[1:]))
```

If `current` leads nowhere, the shell wrapper itself exits `126` or `127` before the launcher runs,
and no hold is recorded. A hold from before the launcher file is read, or caused by the file itself,
is always recorded in the default `~/.local/state/slimemold/launch-holds.log`.

See [Upgrade and rollback](#upgrade-and-rollback) for moving between legacy wrappers and
`slimemold launch`.

## Use the launcher core from an installation wrapper

An installation whose wrappers need code of their own can call the parts directly.
Slime Mold ships an opt-in Python API alongside the existing launch adapters. Installing it does
not change which wrappers Bellhop calls. A wrapper still receives `MODEL EFFORT PROMPT_FILE` and
the harness-specific tail from Bellhop. This API is for those managed starts, not interactive
launches or Ringleader's separate resume and fork commands.

## Prepare before injecting credentials

Select the Slime Mold virtual environment using the installation's configuration. Resolve the
**environment directory** once, then start the wrapper's Python code with that directory's
`bin/python -I`. Do not resolve the Python executable itself: its symlink can point outside the
environment. Use a regular installed package, with each runtime version in its own directory.
The core refuses a non-isolated interpreter or a package outside the resolved runtime.

Call `slimemold.launcher.prepare_launch(harness, args, *, home, runtime_dir=None)` once per wrapper
invocation, including once for each Codex leg. Pass `claude`, `codex`, `pi` or `opencode`, the untouched
argument list, and the absolute account home, not a harness config home. Capture the configured
Bellhop runtime directory before injecting anything. Pass it as an absolute `Path`, or pass
`None` if it is not configured. Without it, the core still checks the Unix URI syntax but cannot
check directory containment. Supply the directory if the wrapper relies on that check.

The core runs the pinned runtime's `slimemold policy start-check --json` first, with closed stdin,
a minimal environment and a 15-second deadline. It only proceeds on a matching allowed reply.
`StartHeld` carries `decision`, `reason`, and `exit_code` (`75` paused, `69` unavailable). Report
the hold and return that status without injecting credentials or launching a harness. Do not retry
via an older launcher after a hold. Invalid launch arguments raise `ValueError`; failures reading
files can raise `OSError`. A rejected invocation has no plan to execute.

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

For a Codex server known to be a permanent launch, a custom wrapper also sets
`SLIMEMOLD_CODEX_PERMANENT=1` for the host, separately from `identity_env`. Do not inherit this
marker from the caller or set it for a worker or an ambiguous origin. The host strips it before
starting the native child.

`slimemold.launch` also sets `PRATFALL_RUN_LOG` to
`<clock state>/child-runs/<agent>.<launch ID>.jsonl`, separately from `identity_env`. A custom
wrapper that wants one-shot Pratfall runs counted for their session sets the same path from
`SLIMEMOLD_LAUNCH_AGENT` and `SLIMEMOLD_LAUNCH_ID` in `identity_env`; for OpenCode, which has
neither, it uses the prompt file's stem and a fresh ID of 32 lowercase hex digits. Never pass on the caller's value: the file name decides the owner.

The wrapper owns harness homes, the executable search path, caller terminal metadata, Git identity,
credential selection and injection, and any hold log. Build an explicit environment for the child.
Set `OPENCODE_CONFIG_DIR`, and `OPENCODE_DB` if you use it, together and only for the `opencode` role.
Preserve the account `HOME` and configured `XDG_STATE_HOME` used by the same Bellhop and clock
instance through injection; bindings and launch records depend on them. The remote Codex UI gets
neither provider nor Git credentials, even when the injector provides both. Don't forward an injected `SLIMEMOLD_PYTHON` override to Pi: the installed extension can
find its own pinned interpreter. Use `exec` where possible so the harness inherits the terminal
and returns its own exit result.

The Codex UI argv retains the managed wrapper's `--dangerously-bypass-hook-trust` flag. The
paired server can run enabled hooks without the usual persisted trust check. Vet the hooks in
the managed Codex home before opting in; see [Codex restart isolation](codex-restart.md).
The installation must keep the private endpoint directory and any aliases in the socket URI
stable through launch. The core compares the resolved endpoint parent with the captured runtime
directory but preserves the literal URI. Pinning the Slime Mold runtime or the child environment
does not pin filesystem aliases. A wrapper can recheck the resolved endpoint parent before exec;
that comparison only describes the path at the instant of the check.

Prompt validation is point-in-time. Claude and Pi reopen the prompt path at startup; only the
Codex server receives the already-read text in argv. Use trusted prompt paths and Bellhop-generated
Claude relay files, and keep their paths and contents protected through harness use. The relay
check validates the argument shape, not the file's contents or provenance.

If injection requires a second process, carry the prepared argv, role and metadata through the
wrapper's private handoff. The handoff isn't a Bellhop argument or an entry point for callers.
Don't resolve the runtime pointer again, rerun the policy check, or accept replacements for the
captured metadata from the injector. Codex server argv contains the developer prompt; do not log
that argv or write the plan to a persistent file. The core rejects a Codex server vector that
already exceeds the platform argument budget; leave room for the wrapper's own handoff, the
adapter's arguments and the final child environment.

## Antigravity worker wrappers

Antigravity uses a separate two-stage API because the injected process must be observed before
it execs `agy`. It supports dispatched spore roles and permanent agents (without
`--require-origin-ack` or a dispatch origin, writing `.gemini/config/agents/<name>.md`, running
`agy --agent <name>`, and passing `permanent_settings` via `agy --settings`), not Slime
Mold resume or forks. `slimemold.launch` also calls `require_antigravity_profile` to require the
`slimemold.antigravity_exit_hook` events in `hooks.json`; custom wrappers using the two-stage API
directly must run that check themselves. It does not establish readiness; the dispatcher still
verifies the original conversation, delivery and answer.

A wrapper with code of its own calls `prepare_antigravity` from `slimemold.antigravity_launch`
before the injection and `exec_antigravity` after it, both under the resolved runtime's isolated
interpreter. `prepare_antigravity` asks the clock policy, checks the arguments and the native home,
records the origin assignment and returns an opaque handoff. Its paths are absolute. `app_home` is
the canonical, private (0700) native home, separate from the account home. `state_home` is the
shared XDG state root, not its `slimemold/clock` descendant. `fleet_root` is the installation's base
for `~/<name>` paths in the fleet role text; its last folder name must match `<name>` so the hook
can tell the agent which absolute path to use. `HOME` is the native home there, so `exec_antigravity`
also puts a link `<name>` to `fleet_root` into it, and `~/<name>/…` works in a shell command as it
is written. It leaves whatever is already in that place alone, says so on stderr and starts the agent
anyway. If the native home is below `fleet_root`, the link leads back up: a tool told to follow links
(`find -L`, `grep -R`, `rg -L`) must not search there. `hooklinesinker` is the absolute executable to
query, after its configured ingestion hook runs. `origin_env` is the original caller's environment.

For a supervised launch the injector must execute this vector exactly (one value per placeholder,
including empty terminal metadata and a single unsplit message):

```text
<RUNTIME>/bin/python -I -B <SOURCE> --fleet-core-injected antigravity <RUNTIME> <TMUX> <PANE> <ACCOUNT_HOME> <APP_HOME> <XDG_CONFIG_HOME> <XDG_DATA_HOME> <XDG_STATE_HOME> <HANDOFF> MODEL EFFORT ROLE --require-origin-ack -- MESSAGE
```

`<SOURCE>` is the resolved `launcher_source`, or the packaged `slimemold/launch.py` of that runtime.
The launcher uses the same vector for every harness. The handoff is for trusted private argv, not a
public flag or credential; do not log it, persist it, or let callers replace it.

The installation owns account selection, XDG config/data, PATH, credentials, subscription, Git
identity, sandbox and hook provisioning. The core restores the admitted native `HOME` and shared
`XDG_STATE_HOME`, drops inherited origin and conversation assignments, and installs the private
startup pointer. It carries the original wall deadline and monotonic cap through injection. After
acknowledgment it execs `agy --model MODEL --effort EFFORT --prompt-interactive INITIAL` in place.
It does not spawn another process for native startup. With no origin assignment no clock receipt
is written; if the supervisor selects acknowledgment, the whole assignment and original deadline
are required. See [the v1 wire protocol](origin-handoff.md) for the ready, ack and receipt records.

On macOS, `sandbox-exec` cannot be nested inside a profile that denies anything: the inner call fails with `sandbox_apply: Operation not permitted`. With Antigravity 1.6.2's own sandbox on and the CLI also wrapped in an outer profile, its command tool exits 71 before the command starts, so the wrapper, not Antigravity, can be the cause.

With Antigravity 1.6.2, two sessions running at once in one app home, from separate working directories, each kept their own messages and completion, and closing one left the other working. This was observed with a local stand-in model and no tool calls, so it says nothing about sign-in or rate limits with a real subscription. In the same setup, `agy` processes that start within the same second write to one log file and overwrite each other's lines. Routing is unaffected, but startup diagnostics can be lost, so start them at least a second apart when the log matters.

For the built-in launcher, `slimemold integration export antigravity` prints both hook groups.
Register the `SessionStart` hook **after** Hooklinesinker ingestion. The default command for a
managed installation uses its stable `current` link, even when launching a version by full path.
A plain virtual environment uses its resolved Python path. The startup hook re-execs the
interpreter pinned at launch.

```sh
/example/runtimes/slimemold/current/bin/python -I -m slimemold.antigravity_hook
```

A stable installation-owned registration shim can exec that vector from a trusted absolute
interpreter value supplied by the wrapper. The core preserves the wrapper's filtered environment;
it does not choose a runtime from injected metadata or require an installation-specific key. Keep
that runtime installed until the launch and hook finish. The hook consumes the first root's slot,
requires the matching initial input and unique local Hooklinesinker process/session, publishes the
original receipt before exact `callboard join`, and injects the role only after the join is
confirmed. It does not send the dispatcher's startup check or write readiness.

Ship the observer that recognizes the installed stage before switching the wrapper. It also
recognizes the legacy `-I -S ... --fleet-injected antigravity` stage. Configure `python_image`
for the actual injected Python executable image (not just the outer adapter), and `native_image`
if the `agy` PATH entry execs another image. Older observers only recognize the legacy stage;
restore the legacy wrapper, hook, and observer pins before rolling back to one.

## Upgrade and rollback

A build without `slimemold launch` requires `wrapper_dir` and the `fleet-<harness>` wrappers.
Restore both and run `slimemold sync` before rolling back to one.

Install the runtime with the core first; leave the existing wrappers selected. Switching wrappers
is a separate change. A replacement wrapper should be able to use the retained legacy wrapper
when a selected older runtime lacks the API, before any check or injection by the new path. It
must not fall back on a failed check, an invalid invocation or an arbitrary import error. For a
planned rollback, restore the wrappers first, then move the runtime pointer. Keep a runtime
version on disk while any session or in-flight launch still uses it.

For an isolated consumer replay on macOS, run `just check-dist` and then:

```sh
uv run --locked python tests/fixtures/replay_launcher.py dist/slimemold-$(uv version --short)-py3-none-any.whl
uv run --locked python tests/fixtures/replay_launcher.py dist/slimemold-$(uv version --short).tar.gz
```

For the installed Antigravity worker and hook:

```sh
uv run --locked python tests/fixtures/replay_antigravity.py dist/slimemold-$(uv version --short)-py3-none-any.whl
uv run --locked python tests/fixtures/replay_antigravity.py dist/slimemold-$(uv version --short).tar.gz
```

The replays use temporary runtimes, a synthetic policy result and injector, and fake harness
binaries. The [Antigravity consumer](../tests/fixtures/antigravity_consumer.py) builds the private
argv itself. Its replay checks that the observer matches that argv, checks the original role, exact
claim and receipt, and fails closed on replay, a replacement root, a non-isolated hook, a bad ack
and a policy hold. It does not activate a wrapper, read the live policy or load real credentials.
For actual native CLI evidence, use a fresh, isolated installation
fixture with the same loopback and network-isolation prerequisites as [the paired QA](origin-handoff.md#disposable-qa).
Neither replay is the upgrade matrix for a replacement installation wrapper.
