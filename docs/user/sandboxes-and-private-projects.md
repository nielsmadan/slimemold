# Sandboxes and private projects

> [!WARNING]
> Slime Mold is pre-alpha. It runs on one Mac today, and commands, files and formats change without
> notice. Follow this page to try it out, not to depend on it.

At the end of this page you know what a spore can touch without a sandbox, how to turn
on the built-in `nono` sandbox in `launcher.toml`, how to verify that it blocks writes and closed
paths, what does not work inside it, and how to stop models that train on requests from seeing
private or client projects. Commands on this page do not change your running fleet unless you edit
your own `~/.config/slimemold/launcher.toml` and `spores/projects.toml`.

**You need:**

- `slimemold` on your `PATH` and an understanding of [Spores and levels](spores-and-levels.md) and
  [Secrets](secrets.md);
- [nono](https://nono.sh) installed on macOS (for the built-in sandbox; tried with `nono 0.84.0`).
  Use the real `nono` binary, never a version manager's shim (`mise which nono` prints the real
  path).

If you test `nono` by hand, point it only at made-up folders and files, never at your real home
folder or keys.

> [!NOTE]
> The `nono` checks on this page were tried on macOS with `nono 0.84.0` using a generated spore
> profile and made-up folders only (never a real home or secret): writes inside the checkout
> succeeded, writes to a sibling folder outside `/tmp` and to a denied folder failed with
> `Operation not permitted`, reading/listing a denied folder failed with `Operation not permitted`,
> `stat` on a known denied filename still returned its size, and reading through a new symlink or
> creating a new hard link to a denied file failed with `Operation not permitted`. A sibling folder
> under `/tmp` was writable because `nono` allows temporary folders.
>
> These parts were **not** run and are described from the code:
>
> - a full dispatched Claude Code or Pi spore running inside `nono` (with `CLAUDE_CODE_SANDBOXED=1`
>   and checkout cleanup);
> - custom sandbox commands, `save_login = true`, `browser` and `swift` tool profiles;
> - live GitHub API verification for `projects.toml` with a training profile.

<a id="1-what-a-worker-can-do-without-a-sandbox"></a>

## 1. What a spore can do without a sandbox

Without `[spore_sandbox]` in `launcher.toml`, a spore runs directly as your OS user. It
can read and write anything your account can read and write, including other repositories, shell
startup files, saved logins, SSH keys and secret stores. Your agent program's permission settings
(such as `claude/settings.json`) only decide whether the agent asks before running a command; in
unattended mode they do not isolate the process.

Adding a profile to `[spore_sandbox.profiles]` confines **only** the spores and job
sessions on that profile. Every other spore profile and every standing agent continues to run
without a sandbox.

## 2. Turn on the built-in `nono` sandbox

Slime Mold can generate a per-spore `nono` profile for **Claude Code**, **Codex**, **Pi** and
**Antigravity** on macOS.

1. Create a private checkout root outside `/tmp` and `$TMPDIR`:

   ```sh
   mkdir -m 700 ~/first-fleet/spore-checkouts
   ```

2. Add a separate sandboxed profile and level so `first-fleet`'s existing `claude-low` profile (used
   for `garden`, which is not a Git repository) keeps working. A sandboxed profile requires a
   `[spore_sandbox.repositories]` entry for every project it handles; without one, `dispatch`
   refuses with `missing spore_sandbox.repositories.<project> for spore profile <profile>`.

   Add `claude-boxed` to `~/first-fleet/definitions/spores/profiles.toml`:

   ```toml
   [claude-boxed]
   harness = "claude"
   model = "haiku"
   effort = "low"
   ```

   And a `boxed` level to `~/first-fleet/definitions/spores/levels.toml`:

   ```toml
   [boxed]
   anthropic = "claude-boxed"
   ```

3. Add the smallest working sandbox configuration to `launcher.toml` (keep the file mode `600`
   inside a mode `700` folder):

   ```toml
   [spore_sandbox]
   root = "~/first-fleet/spore-checkouts"

   [spore_sandbox.nono]
   program = "/opt/homebrew/bin/nono"
   tools = ["gh"]
   deny_read = ["~/.config/sops", "~/Library/Application Support/sops"]

   [spore_sandbox.profiles]
   claude-boxed = "nono"

   [spore_sandbox.repositories]
   sprout = "https://github.com/owner/sprout.git"
   ```

   Replace `program` with the real path to `nono` (for example the output of `mise which nono`),
   `deny_read` with the folders holding your secrets key and other saved logins, and `repositories`
   with each project's Git URL or local clone path. `root`, `program`, `profiles` and `repositories`
   are required for `nono`; `tools`, `deny_read`, `write`, `read_protected` and `env` are optional.

4. Configure sign-in and secret filtering. Because `nono` closes the macOS keychain and SSH keys:

   - For **Claude Code**, inject `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`) through
     `[injector]`.
   - For **Codex**, use an injected key for the active custom provider or set up a separate
     spore sign-in. See [Add a Codex spore](#add-a-codex-spore).
   - For **Antigravity**, configure a gateway URL and API key or set up a separate spore sign-in.
     See [Add an Antigravity spore](#add-an-antigravity-spore).
   - For **Git over HTTPS**, inject `GH_TOKEN` and point `GIT_CONFIG_GLOBAL` and `GH_CONFIG_DIR`
     under `[spore_sandbox.nono.env]` at spore-only paths so `gh` does not trip on a denied
     `~/.config/gh`. (SSH origins can be cloned, but the spore cannot push to them.)

     ```toml
     [spore_sandbox.nono.env]
     GIT_CONFIG_GLOBAL = "~/first-fleet/spore-gitconfig"
     GH_CONFIG_DIR = "~/first-fleet/spore-gh"
     ```

     `spore-gh` need not exist. `spore-gitconfig` includes your own config and selects `gh` for
     GitHub HTTPS:

     ```ini
     [include]
     	path = ~/.gitconfig
     [credential "https://github.com"]
     	helper = !gh auth git-credential
     ```
   - To narrow which secrets a spore receives, use the table form in
     `[spore_sandbox.profiles]`:

     ```toml
     [spore_sandbox.profiles]
     claude-boxed = { sandbox = "nono", secrets = ["CLAUDE_CODE_OAUTH_TOKEN", "GH_TOKEN"] }
     ```

     Without `secrets`, a `nono` spore receives **every** secret listed for its agent program.
     Every name in `required_secrets` must stay in `secrets`; `secrets = []` is valid only when
     `required_secrets` is empty.

5. Validate the configuration:

   ```sh
   slimemold sync
   ```

   `sync` checks that each named profile exists in `spores/profiles.toml`, that `nono` can confine
   its agent program, and that `secrets` only names secrets listed for that agent program. The
   `nono` binary, folders and checkout root are checked again at each start, before cloning.

<a id="add-a-codex-worker"></a>

### Add a Codex spore

Choose a profile with `harness = "codex"` in `spores/profiles.toml`, such as `codex-boxed`. Select
`"nono"` for it and set `[codex].home` to match `[homes].codex` in `config.toml`.

```toml
[spore_sandbox.profiles]
codex-boxed = "nono"

[codex]
home = "~/first-fleet/codex"
```

Set up the profile's injected provider key or its file-store sign-in, then run `slimemold sync`.
See [sign-in for sandboxed Codex spores](secrets.md#sign-in-for-sandboxed-codex-spores).

On macOS, Codex in `nono` uses `/etc/ssl/cert.pem` for TLS verification. A launcher's explicit
`CODEX_CA_CERTIFICATE`, `SSL_CERT_FILE` or `SSL_CERT_DIR` takes precedence. If the default bundle
is missing, set `CODEX_CA_CERTIFICATE` in `[codex.env]` to a PEM CA bundle the spore can read.

`nono` confines the Codex app-server, remote terminal and their tools. Both Codex processes share
one mode `0700` `CODEX_HOME` beside the checkout, with a private SQLite database and read-only links
to the shared configuration (`config.toml`, `AGENTS.md`, `hooks.json` and `skills` where present).
When the shared `skills` directory exists, install or update its bundled skills from a regular Codex
session. The launcher trusts the checkout for each launch. Active spore transcripts stay one level
deeper than ordinary sessions, at `sessions/worker-<attempt>/YYYY/MM/DD/rollout-….jsonl` (32
lowercase hex characters), and archived transcripts stay under `archived_sessions/worker-<attempt>/`
in the shared Codex home after cleanup. Point history readers at the shared Codex home where both
folders are real directories; the native picker uses dated directories for ordinary sessions. The
spore's `session_index.jsonl` stays private, so history readers
that fall back to the first prompt show it as the session's title. For locking and sandbox internals,
see [Codex spores in nono](../launcher.md#codex-spores-in-nono).

<a id="add-an-antigravity-spore"></a>

### Add an Antigravity spore

Choose a profile with `harness = "antigravity"` in `spores/profiles.toml`, such as
`antigravity-boxed`. Select `"nono"` for it and keep `[antigravity].home` equal to
`[homes].antigravity` and `[antigravity_spore].home` in `config.toml`.

```toml
[spore_sandbox.profiles]
antigravity-boxed = "nono"

[antigravity]
home = "~/first-fleet/antigravity"
```

Configure either `AGY_LLM_GATEWAY_URL` with `AGY_LLM_GATEWAY_API_KEY` or a separate
`antigravity_auth_dir`, then run `slimemold sync`. See
[sign-in for sandboxed Antigravity spores](secrets.md#sign-in-for-sandboxed-antigravity-spores).

Each spore runs in a private mode `0700` home beside its checkout (`.spore-<attempt>.antigravity`)
on the same filesystem as the shared Antigravity home, with `--no-server`,
`"enableTerminalSandbox": false` and `"trustedWorkspaces": ["<checkout>"]`.
Shared configuration is copied without symlinks (leaving out `agents/`, `projects/` and
`slimemold.antigravity_exit_hook` handlers) and stays read-only inside `nono`, while
`cache/onboarding.json` stays writable as private cache. The spore cannot
read, write or connect to the shared Antigravity home or another spore's private home.

While a spore runs, its conversation stays in its private home, so other readers (such as
Hooklinesinker history views, Slimetrail and Slugline) see the conversation only after close. After
verified exit, cleanup validates each conversation UUID before moving anything and moves `brain/`,
`annotations/` and `conversations/<uuid>.db` (last, with no SQLite side files or recovery files at
the destination) into the shared home
without overwriting existing files, updates Slime Mold's recorded home so transcripts remain
readable, and removes the private home. `conversation_summaries.db` stays private, so readers fall
back to `conversations/<uuid>.db`. Any unsafe entry, conflict or changed sign-in link retains the
private home with a reason. For internals, see
[Antigravity spores in nono](../launcher.md#antigravity-spores-in-nono).

## 3. What it allows and refuses

| Area | Allowed inside `nono` | Refused or closed |
| --- | --- | --- |
| Filesystem reads | `/` except denied paths | `nono`'s `deny_credentials` group (`nono profile groups deny_credentials` lists it), `deny_read`, `injector.store` and `forbidden_stores`, and container engine folders (Docker, Colima, Lima, OrbStack, Rancher Desktop, Podman) |
| Filesystem writes | Assigned clone (`spore-<attempt>`), spore's own session directory, private Codex or Antigravity home, temporary folders, `tools` and `write`, plus required state (`slimemold`, `bellhop`, `hooklinesinker`, `callboard`, Bellhop runtime) | Everything else, including other repositories, shared agent program settings (except Claude `sessions/` registry files and Pi lock files), copied Antigravity config files, and moving/replacing granted or parent folders |
| Network | Outbound network | Outbound connections to default tmux sockets, Bellhop tmux sockets, default `agent-browser` sockets, container engine sockets, and other Antigravity homes |
| Credentials | `required_secrets` / `optional_secrets` allowed by `secrets`, Pi sign-in, spore-only Codex or Antigravity sign-in when configured and selected | macOS keychain, SSH keys, ordinary Codex and Antigravity sign-ins for those spores, and withheld secrets for that agent program |

`deny_read` names files and folders that these spores can neither read nor write, nor connect to a
socket there. Links that lead there do not help a spore, and it cannot make a hard link to such a
file. Only a hard link that exists already stays open. A path that does not exist yet is closed too,
in case it comes later. A spore cannot list a closed folder, but can see whether a name it knows
exists, and its size.

A spore clones whole folders only within the places it may write to. Elsewhere most tools copy
file by file.

**Check that it holds** by testing with made-up files (never a real home or secret):

- Try writing a file outside the allowed workdir into a sibling folder **outside `/tmp` and
  `$TMPDIR`**: it fails with `Operation not permitted`. (`nono` allows writes inside temporary
  folders, so a sibling under `/tmp` is writable.)
- Try reading a file inside a denied folder or listing that folder: both fail with
  `Operation not permitted`.
- Try creating a symlink or new hard link to a denied file: reading through the symlink and
  creating the hard link both fail with `Operation not permitted`.
- For a real spore, confirm `slimemold spore start` returns `ready` with its assigned
  clone under `spore_sandbox.root/spore-<attempt>` and that `slimemold spore close` removes the
  clean clone (or `tick --apply` removes it once exited).

## 4. What does not work in `nono`

- **OpenCode:** the built-in `nono` sandbox refuses OpenCode profiles.
- **Nested sandboxes on macOS:** macOS cannot run a second sandbox inside `nono`.
  - With `tools = ["browser"]`, Slime Mold sets `AGENT_BROWSER_ARGS=--no-sandbox` and a per-spore
    `AGENT_BROWSER_SOCKET_DIR` under `/tmp`. `~/.agent-browser` stays read-only, so install the
    browser outside.
  - With `tools = ["swift"]`, Slime Mold adds a role note telling the spore to pass
    `--disable-sandbox` to `swift build`, `swift package`, `swift run` and `swift test`. SwiftPM's
    settings stay read-only.
- **Docker, Colima, Lima, OrbStack, Rancher Desktop and Podman:** their folders and sockets are
  closed so a spore cannot run commands on the host through a VM or daemon.
- **Default tmux and Bellhop sockets:** blocked; each spore gets its own private `TMUX_TMPDIR`.
- **Persistent agent program state:** Claude Code prompt history and one-time prompts, and Pi's
  model list, are read-only and cannot be saved by a spore. Answer one-time prompts outside once.
- **Claude Code checkout path limit:** checkout paths longer than 200 characters are refused
  (shorten `spore_sandbox.root`).
- **SSH pushes:** SSH keys are closed, so pushing to an SSH origin fails.

## 5. Which projects a model may see (`projects.toml`)

Some model providers train on requests. To keep private or client code away from those profiles,
add `definitions/spores/projects.toml` beside `profiles.toml`. Once this file exists, every project
not listed in it counts as `client`, so `garden` does too if you omit it (which still allows
`trains_on_requests = false` profiles such as `claude-low`). If `launcher.toml` has
`[spore_sandbox.repositories]`, `slimemold sync` requires every project named in `projects.toml`
to appear there too, so leave out non-Git projects like `garden`:

```toml
allow_own_private = false

[projects]
sprout = "open_source"
compost = "own_private"
client-app = "client"
```

Mark each profile in `definitions/spores/profiles.toml` with `trains_on_requests`:

```toml
[claude-low]
harness = "claude"
model = "haiku"
effort = "low"
trains_on_requests = false
```

While `projects.toml` exists, any project omitted from `[projects]` counts as **`client`**, and any
profile omitting `trains_on_requests` counts as **`true`**.

| Project class | `trains_on_requests = false` | `trains_on_requests = true` or omitted |
| --- | --- | --- |
| `open_source` | Allowed | Only after public GitHub access is confirmed over HTTPS without a token |
| `own_private` | Allowed | Only with `allow_own_private = true` (default `false`) |
| `client` | Allowed | Never |

These rules apply to **spores and job sessions, sandboxed or not**, however the job was started,
and repeat at both `dispatch` and every `spore start`. During `--level` selection,
Slime Mold filters out disallowed profiles before applying subscription pacing; if none remain,
`dispatch` exits `1` without recording a request.

### What `projects.toml` does NOT protect against

- **What you put in the prompt or brief.** The model provider receives the spore's brief,
  instructions, Callboard messages and tool output alongside repository code. Do not paste content
  from a private or client project into an `open_source` task's brief or messages.
- **Reading other folders on disk.** `projects.toml` only controls which profile Slime Mold selects
  for `--project`; without a sandbox (`[spore_sandbox]`), a spore can still read other folders on
  the machine.
- **Non-GitHub hosts, missing repository entries or unreachable APIs.** For a training profile on
  `open_source`, Slime Mold looks up the repository URL or local clone path in
  `[spore_sandbox.repositories]` in `launcher.toml` (which also requires `[spore_sandbox].root`
  in the file, though the folder is only used when cloning for a sandboxed spore). For a local
  clone, it reads the single `origin` remote (HTTPS, `ssh://`, `git://` or `git@github.com:`) and
  verifies it through `https://api.github.com/repos/<owner>/<repo>` without a token. This applies
  to ordinary unsandboxed spores too; without the entry, dispatch fails with
  `unknown repository, set spore_sandbox.repositories for this project`. Private repositories,
  non-GitHub hosts, timeouts and inconclusive responses all refuse the profile. A public GitHub
  repository still needs `open_source` in `projects.toml`.

## Undo

Before turning off the sandbox for a profile, stop dispatching to it and let its running and
waiting spores finish: **a profile without an entry in `[spore_sandbox.profiles]` starts without a
sandbox.**

1. Remove the `[spore_sandbox]`, `[spore_sandbox.nono]`, `[spore_sandbox.nono.env]`,
   `[spore_sandbox.profiles]` and `[spore_sandbox.repositories]` tables from `launcher.toml` (or
   remove only the profile you no longer want confined).
2. Remove `claude-boxed` from `profiles.toml` and `[boxed]` from `levels.toml`, then run
   `slimemold sync`.
3. If you added `definitions/spores/projects.toml`, remove `trains_on_requests` from profiles you
   keep and delete `projects.toml`.
4. Delete `~/first-fleet/spore-gitconfig` if you created it. Remove `~/first-fleet/spore-checkouts`
   only when it is empty, using `rmdir`:

   ```sh
   rmdir ~/first-fleet/spore-checkouts
   ```

   If `rmdir` refuses, one or more checkouts still remain and may hold unsaved work. Inspect them
   before deleting anything.

## In full

### `tools` folders and overrides

| Name | Folders opened | Variable overrides |
| --- | --- | --- |
| `cargo` | `~/.cargo/registry`, `~/.cargo/git`, `~/.cargo/advisory-dbs` | `CARGO_HOME` |
| `npm` | `~/.npm`, `~/Library/Caches/node-gyp` | `npm_config_cache`, `NPM_CONFIG_CACHE` |
| `pnpm` | `~/Library/pnpm/store`, `~/Library/pnpm/package-manager-store`, `~/Library/Caches/pnpm` | `PNPM_HOME`, `XDG_DATA_HOME`, `XDG_CACHE_HOME` |
| `swift` | `~/Library/Caches/org.swift.swiftpm` | — |
| `mise` | `~/.local/state/mise`, `~/Library/Caches/mise` | `MISE_STATE_DIR`, `MISE_CACHE_DIR`, `XDG_STATE_HOME`, `XDG_CACHE_HOME` |
| `gh` | `~/.local/state/gh`, `~/.cache/gh` | `XDG_STATE_HOME`, `XDG_CACHE_HOME` |
| `uv` | `~/.cache/uv` | `UV_CACHE_DIR`, `XDG_CACHE_HOME` |
| `browser` | none (sets `AGENT_BROWSER_ARGS=--no-sandbox` and per-spore `AGENT_BROWSER_SOCKET_DIR` under `/tmp`; must not lie inside a folder named `agent-browser`; role tells the spore to save files under `$TMPDIR`) | set under `[spore_sandbox.nono.env]` |
| `caches` | `~/.cache`, `~/Library/Caches` | `XDG_CACHE_HOME` |

Set variable overrides under `[env]`, `[<harness>.env]` or `[spore_sandbox.nono.env]`. Apart from
`XDG_DATA_HOME`, `XDG_STATE_HOME` and `XDG_CACHE_HOME`, a spore does not inherit them
from the dispatcher even if named in `pass`. Missing tool folders are created at start.

### Other `[spore_sandbox.nono]` and profile keys

- `write`: existing folders (no symlinks) spores may write to besides the clone and tools.
- `read_protected`: files `nono` protects by default (such as `~/.npmrc`) that spores may read.
  Missing files are skipped; files a spore could replace are refused. Shell startup files stay
  protected because they often hold secrets; commands run without them and `PATH` comes from the
  launcher.
- `deny_read`: files and folders that these spores can neither read nor write, nor connect to a
  socket there. Links that lead there do not help a spore, and it cannot make a hard link to such
  a file. Only a hard link that exists already stays open. A path that does not exist yet is closed
  too, in case it comes later. Any path a spore needs (clone root, session folders, origins of
  local clones, program folders, settings, runtime, `read_protected`) is refused.
- `codex_auth_dir` names an optional private directory for a spore-only Codex file-store sign-in. See
  [sign-in for sandboxed Codex spores](secrets.md#sign-in-for-sandboxed-codex-spores).
- `antigravity_auth_dir` names an optional private directory for a spore-only Antigravity sign-in
  (`antigravity-oauth-token`) when not using gateway mode. See
  [sign-in for sandboxed Antigravity spores](secrets.md#sign-in-for-sandboxed-antigravity-spores).
- `env`: fixed non-secret values passed on the command line to `nono` (never secrets).
  `TMUX_TMPDIR`, `CLAUDE_CODE_SANDBOXED` and the standard launcher reserved names are refused here.
- `save_login` allows a Pi spore to write `auth.json` so a refreshed login persists. It is off by
  default. Enable it only for spores you trust like an unsandboxed agent. Pi executes an API key
  value starting with `!` as a command.
- `nono` profile delivery: the generated profile is passed through an anonymous pipe (`/dev/fd/<n>`),
  never written to disk.

### Path and symlink guards

- `write`, `tools`, `TMPDIR` and Bellhop's runtime folder are refused if a non-system symlink leads
  to them, or if they contain or lie inside the checkout root, agent program homes, Slime
  Mold/Bellhop/nono settings or state, agent definitions, wrapper folder, or Slime Mold's
  runtime/Python, or contain the launcher file, `nono` program, injector, secrets store, or
  `path_first`/`path_last` folders.
- For `write` and `tools`, this also applies to container engine folders, `~/.agent-browser`,
  tmux/Bellhop socket folders, `/var/run`, the agent program binary, and folders on `PATH`.
- A spore cannot move, remove or symlink-replace any granted folder or its parent folders. It
  clones whole folders only within the places it may write to. Elsewhere most tools copy file by
  file.
- Paths containing `$`, `*`, `?`, `"`, `\` or unprintable characters are refused by `nono`.
- For Claude Code, `sessions/` must be a real directory (not a link), and spores may write only
  regular files matching `<pid>.json` / `<pid>.<hash>.key` (plus temp key files) and set the
  folder's mode; unlinking `*.json` / `*.key` is denied (the next Claude Code that starts outside
  clears them). Slime Mold sets `CLAUDE_CODE_SANDBOXED=1`
  (undocumented by Anthropic) to skip the fresh-clone trust prompt.
- Every sandboxed Pi spore, also with a custom sandbox command, starts with `--no-approve`. Pi then
  skips its project trust prompt, which nobody could answer, and the repository's trust-gated
  resources, such as `.pi` extensions, packages and MCP servers, and `.agents/skills`. It still
  reads `AGENTS.md`, `CLAUDE.md` and the `sessionDir` setting in `.pi/settings.json`, which Pi looks
  up before it decides on trust.

### Known limits

- **Shared Slime Mold state:** spores share `dispatch.sqlite3` and state folders. This sandbox
  holds back mistakes and ordinary misbehaviour, not an attacker trying to take over the
  installation.
- **Shared temporary and `tools` caches:** spores share `/tmp` and `tools` folders with each other
  and with your sessions outside. Code changed in `~/.npm`, pnpm's `package-manager-store` or mise
  trusted configs can affect outside sessions. Name only the tools your spores need.
- **Outside browser debugging port:** Chrome writes its debugging port into the shared temporary
  folder and spores can connect to localhost ports; if `XDG_RUNTIME_DIR` is spore-writable,
  `agent-browser`'s folder there can be renamed.
- **Claude Code `sessions/`:** a spore can write session files for any PID (not only its own) or
  change `sessions/`'s mode.
- **`/bin/ps`:** runs outside the sandbox (macOS refuses setuid binaries inside Seatbelt) and can
  expose environment variables of other same-user processes, including withheld secrets.
- **Injector:** a spore can read and run the injector binary. Deny the store's key and any extra
  credential files in `deny_read` (for SOPS with age, `~/Library/Application Support/sops` or
  `$XDG_CONFIG_HOME/sops`).
- **Pre-existing hard links:** a hard link created outside before launch stays open even if the
  original path is under `deny_read`.
- **Moved sockets and daemon paths:** a Codex daemon socket under `/tmp`, a tmux server started
  with `-S` or custom `TMUX_TMPDIR`, or moved container homes (`COLIMA_HOME`, `LIMA_HOME`) stay
  reachable.

### Checkouts and cleanup

- Create `spore_sandbox.root` with mode `0700`, owned by the dispatching user, outside `/tmp` and
  `$TMPDIR`.
- Before launch, Slime Mold creates a full clone at `spore_sandbox.root/spore-<attempt>` at the
  origin's default HEAD. For a training profile on an `open_source` project, it verifies GitHub
  public access first and disables global and system Git config during clone so URL rewrites cannot
  redirect to another repo.
- After verified exit, `spore close` and `spore retire` report the checkout as `removed` or
  `retained`. Cleanup checks that the origin still has every local ref (and stash) and preserves
  staged, modified, untracked work or in-progress Git operations. Repository-ignored files are
  disposable; `close` treats old branch reflog entries as disposable after acceptance, while
  `retire` checks them.
- A clone or sandbox startup failure stops the launch and `spore start` reports the failure.
- For Claude Code and Pi with `nono` or `{session_dir}`, Slime Mold creates a mode `0700` session
  directory under `projects/` or `sessions/` in the agent program's home, refusing symlinks anywhere
  in the path, another owner, or an existing non-directory.
- For finished, accepted spores whose `spore close` returned before exit, `slimemold tick --apply`
  runs cleanup automatically (see
  [Ending, closing and automatic cleanup](spores-and-levels.md#ending-closing-and-automatic-cleanup)).
  Because `tick --apply` verifies the origin in the clock's child environment (without extra
  credentials), a private origin unreadable by the account's Git config fails the clone, is reported
  once as `retained` after three ticks while keeping the folder, and can be removed afterwards with
  `spore close` from a session with access. Manual `spore close` also cleans up a dropped sandboxed
  spore's checkout after verified exit, whereas `tick --apply` leaves dropped checkouts alone.

### Another sandbox command

Instead of `"nono"`, a profile in `[spore_sandbox.profiles]` can specify a command list:

```toml
[spore_sandbox.profiles]
pi-other = ["/opt/example/bin/confine", "--workdir", "{workdir}", "--allow", "{session_dir}", "--"]
```

- The first element must be an absolute path. `{workdir}` is required as a separate word.
- `{session_dir}` is optional and expands to the spore's per-checkout session directory (Claude
  Code and Pi only; refused for Codex, Antigravity and OpenCode). Unknown `{word}` placeholders are
  refused.
- Slime Mold appends the agent program command after your list, and your sandbox must `exec` it in
  place. Both Codex legs run inside the sandbox. Configure the policy to allow the agent program,
  session tools and their children to use installation state, messaging sockets, temporary files,
  the agent program home and `/dev/null` (plus process listing for ancestry checks), and refuse
  default/outside tmux sockets and any socket that runs commands outside the sandbox.
- For sandboxed Claude Code with read-only settings, passing `CLAUDE_CODE_SANDBOXED=1` (undocumented
  by Anthropic) avoids the fresh-clone folder trust prompt.
- `secrets`, `deny_read` and other `nono` keys do **not** apply to a custom command: spores get all
  secrets of their agent program.

### Rollback

- **Past Antigravity `nono` support.** Stop dispatching to the affected profiles. Finish their
  queued work and clean up their spores (so conversations move to the shared home) before removing
  the Antigravity profile entries and `antigravity_auth_dir`. Keep compatible settings for other
  harnesses. See
  [rolling back past Antigravity spore sandbox support](updating-and-rolling-back.md#rolling-back-past-antigravity-spore-sandbox-support).
- **Past Codex `nono` support.** Stop dispatching to the affected profiles. Finish their queued
  work and clean up their spores before removing the Codex profile entries and `codex_auth_dir`.
  Keep compatible settings for other harnesses. See
  [rolling back past Codex spore sandbox support](updating-and-rolling-back.md#rolling-back-past-codex-spore-sandbox-support).
- **Past `nono`:** older Slime Mold versions refuse `[spore_sandbox.nono]` and `"nono"` profiles.
  First replace each `"nono"` profile with a custom sandbox command list (do **not** delete the
  entry, or the profile starts unsandboxed in both versions), or stop dispatching to that profile and
  let waiting tasks finish before deleting it. Then remove `[spore_sandbox.nono]` and
  `[spore_sandbox.nono.env]`.
- **Past `{session_dir}`:** install a build that supports `{session_dir}` before adding it to
  `launcher.toml`, and remove `{session_dir}` before switching to an older build (older builds pass
  it literally).
- **Past `projects.toml`:** older builds ignore `projects.toml` and reject `trains_on_requests` in
  `profiles.toml`. Stop using training profiles first, then remove `trains_on_requests` from kept
  profiles.

## Where to go next

- [Spores and levels](spores-and-levels.md): dispatch, start, accept, finish, close, levels and
  model benchmarks.
- [Secrets](secrets.md): injectors, `required_secrets`, `optional_secrets` and safe checks.
- [Launcher internals and wrapper API](../launcher.md#sandbox-spores): contributor notes
  and [launcher example](../launcher.example.toml).
- [All guides](README.md): the full list of user guides.
