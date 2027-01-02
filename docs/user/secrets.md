# Secrets

> [!WARNING]
> Slime Mold is pre-alpha. It runs on one Mac today, and commands, files and formats change without
> notice. Follow this page to try it out, not to depend on it.

At the end of this page you have tested a separate `~/first-fleet/test-launcher.toml` that passes
only the variables you name, gets a made-up key from an injector script, and refuses to start if a
required key is missing. You also know how to check whether a key arrived without printing its
value, what to do when a start says a secret is missing, and how to carry the same setup over to
your real `~/.config/slimemold/launcher.toml` when you are ready. Steps 1 to 4 leave
`~/.config/slimemold/launcher.toml` untouched; they create temporary files under `~/first-fleet`
until you remove them in the last section.

**You need:**

- `slimemold` on your `PATH` and `/etc/slimemold/clock.toml` in place (steps 2 and 3 of
  [Getting started](getting-started.md)). Steps 1 to 4 create their own temporary files under
  `~/first-fleet`; `gardener` running (steps 4 to 7) is only needed for step 5;
- made-up key names and values for the trial. Never put a real secret value into `launcher.toml` or
  paste one into a terminal transcript.

If `~/.config/slimemold` belongs to a fleet you depend on rather than the Getting started example,
you can still run steps 1 to 4 safely (they use only `~/first-fleet/test-launcher.toml`), but do
not run step 5 against it.

> [!NOTE]
> The `slimemold launch` steps and error messages on this page were tried on macOS with Slime Mold
> `0.6.2+c0f6eb8c0251` and a temporary stand-in `opencode` script using made-up values only. These
> parts were **not** run:
>
> - step 5 (starting `gardener` with a real Claude Code login and a real secret store or password
>   manager);
> - `forbid_caller_store = true`, `forbidden_stores`, `nono` `secrets` filtering, and the remote
>   Codex UI (`codex-ui`) secret omission (all described from the code).

`slimemold launch` starts from an empty environment, not your shell's. It passes on a short list of
ordinary variables (such as `USER`, `SHELL`, `LANG`, `TERM`, `TMPDIR`, `XDG_*` and `LC_*`), sets
`HOME`, `PATH` and the configured agent program homes, adds what you name in `launcher.toml`, and
adds the non-empty secrets you list. Everything else is dropped, including `SSH_AUTH_SOCK`. For the
complete list and reserved variable names, see [What is passed on, in full](#what-is-passed-on-in-full).

## 1. Pass a caller variable and set fixed values

Use `pass` for non-secret settings that should come from whoever starts the agent. Use `[env]` for
fixed non-secret values shared by every agent program, and `[<harness>.env]` for values meant only
for one agent program.

To test without touching `~/.config/slimemold/launcher.toml` or spending a model turn, make a
temporary stand-in `opencode` script and a one-line prompt file (OpenCode has the simplest
`slimemold launch` arguments: `opencode <model> <effort> <prompt_file> -- <message>`):

```sh
mkdir -p ~/first-fleet/bin ~/first-fleet/opencode ~/first-fleet/prompts
cat <<'EOF' > ~/first-fleet/bin/opencode
#!/bin/sh
for name in SSH_AUTH_SOCK EXAMPLE_REGION EXAMPLE_FIXED EXAMPLE_MODE EXAMPLE_API_KEY EXAMPLE_OPTIONAL_KEY EXAMPLE_UNLISTED EXAMPLE_STORE_FILE EXAMPLE_REQUIRE_SECRETS; do
  if [ -n "$(eval "printf '%s' \"\${$name:-}\"")" ]; then
    echo "$name=set"
  else
    echo "$name=unset"
  fi
done
EOF
chmod 700 ~/first-fleet/bin/opencode
echo 'Check prompt.' > ~/first-fleet/prompts/check.md
```

Write `~/first-fleet/test-launcher.toml` with `pass`, `[env]`, and `[opencode.env]`:

```sh
cat <<EOF > ~/first-fleet/test-launcher.toml
path_first = ["$HOME/first-fleet/bin"]
pass = ["EXAMPLE_REGION"]

[env]
EXAMPLE_FIXED = "value"

[opencode]
home = "$HOME/first-fleet/opencode"

[opencode.env]
EXAMPLE_MODE = "check"
EOF
chmod 600 ~/first-fleet/test-launcher.toml
```

Run `slimemold launch` with `--config`, an absolute path, one variable from `pass`, one unlisted
variable, and a fake `SSH_AUTH_SOCK`:

```sh
EXAMPLE_REGION=eu-west EXAMPLE_UNLISTED=drop-me SSH_AUTH_SOCK=/tmp/fake.sock \
  slimemold launch --config "$HOME/first-fleet/test-launcher.toml" opencode example/model none "$HOME/first-fleet/prompts/check.md" -- "hello"
```

```text
SSH_AUTH_SOCK=unset
EXAMPLE_REGION=set
EXAMPLE_FIXED=set
EXAMPLE_MODE=set
EXAMPLE_API_KEY=unset
EXAMPLE_OPTIONAL_KEY=unset
EXAMPLE_UNLISTED=unset
EXAMPLE_STORE_FILE=unset
EXAMPLE_REQUIRE_SECRETS=unset
```

`EXAMPLE_UNLISTED` and `SSH_AUTH_SOCK` are dropped, while `EXAMPLE_REGION`, `EXAMPLE_FIXED`, and
`EXAMPLE_MODE` arrive. Always pass `--config` with an absolute path when testing a separate file:
without `--config`, `slimemold launch` reads `~/.config/slimemold/launcher.toml` in your OS
account's home directory, even if `HOME` or `XDG_CONFIG_HOME` points elsewhere.

Values in `[env]` and `[<harness>.env]` that start with `~/` expand to your account's home
directory. Keep any launcher file and its folder writable only by its owner (`chmod 600` on the
file, `chmod 700` on the folder when tightening it). Never put a credential in `pass`, `[env]`, or
`[<harness>.env]`: secrets belong in `required_secrets` or `optional_secrets`, and a launcher file
holds only names and paths, never secret values.

**If `slimemold launch` exits `69` with `cannot use the launcher file`,** check that the file is a
regular file (not a symlink) with one hard link, owned by you (or root, or the owner of the
installed Slime Mold), and that neither the file nor its folder is writable by group or others.

## 2. Require a secret for an agent program

List the names of keys an agent program needs under its own table:

- `required_secrets`: the start fails with exit `1` if any listed name is unset or empty (`""`).
- `optional_secrets`: passed only when set and non-empty; skipped otherwise.

A name cannot appear in both lists, and names starting with `LC_` are refused in secret lists
because `LC_*` variables always pass from the caller.

Update `~/first-fleet/test-launcher.toml` to add both lists under `[opencode]`:

```sh
cat <<EOF > ~/first-fleet/test-launcher.toml
path_first = ["$HOME/first-fleet/bin"]
pass = ["EXAMPLE_REGION"]

[env]
EXAMPLE_FIXED = "value"

[opencode]
home = "$HOME/first-fleet/opencode"
required_secrets = ["EXAMPLE_API_KEY"]
optional_secrets = ["EXAMPLE_OPTIONAL_KEY"]

[opencode.env]
EXAMPLE_MODE = "check"
EOF
chmod 600 ~/first-fleet/test-launcher.toml
```

Run it without setting `EXAMPLE_API_KEY`:

```sh
slimemold launch --config "$HOME/first-fleet/test-launcher.toml" opencode example/model none "$HOME/first-fleet/prompts/check.md" -- "hello"
```

```text
slimemold launch: missing required secrets: EXAMPLE_API_KEY
```

The command exits with `1`. Setting `EXAMPLE_API_KEY=""` produces the same refusal.

Without an `[injector]` table, `slimemold launch` takes those named secrets from the caller's
environment. That works for a manual test or a standing agent started from a shell that already
holds the variable, but a spore started by `slimemold dispatch` inherits no secrets: any secret a
spore needs must come from an `[injector]`.

Now run it with a made-up value:

```sh
EXAMPLE_REGION=eu-west EXAMPLE_UNLISTED=drop-me EXAMPLE_API_KEY=fake-value SSH_AUTH_SOCK=/tmp/fake.sock \
  slimemold launch --config "$HOME/first-fleet/test-launcher.toml" opencode example/model none "$HOME/first-fleet/prompts/check.md" -- "hello"
```

```text
SSH_AUTH_SOCK=unset
EXAMPLE_REGION=set
EXAMPLE_FIXED=set
EXAMPLE_MODE=set
EXAMPLE_API_KEY=set
EXAMPLE_OPTIONAL_KEY=unset
EXAMPLE_UNLISTED=unset
EXAMPLE_STORE_FILE=unset
EXAMPLE_REQUIRE_SECRETS=unset
```

`EXAMPLE_API_KEY` arrives, and `EXAMPLE_OPTIONAL_KEY` stays unset because nothing set it.

## 3. Add an injector

An injector is a program that reads your secret store (for example a password manager or encrypted
file), sets the secret variables in the environment, and replaces itself with the command it was
given (`exec "$@"`). Slime Mold runs it between checking the launcher file and starting the agent
program.

Create a made-up secrets file (mode `600`, fake value only) and an injector script:

```sh
printf 'EXAMPLE_API_KEY=fake-injected-value\n' > ~/first-fleet/secrets.env
chmod 600 ~/first-fleet/secrets.env
cat <<'EOF' > ~/first-fleet/bin/with-secrets
#!/bin/sh
set -eu
if [ "${EXAMPLE_REQUIRE_SECRETS:-0}" != "1" ]; then
  echo "with-secrets: missing EXAMPLE_REQUIRE_SECRETS" >&2
  exit 2
fi
if [ -n "${EXAMPLE_STORE_FILE:-}" ] && [ -f "$EXAMPLE_STORE_FILE" ]; then
  while IFS='=' read -r key value || [ -n "$key" ]; do
    [ -n "$key" ] && export "$key=$value"
  done < "$EXAMPLE_STORE_FILE"
fi
exec "$@"
EOF
chmod 700 ~/first-fleet/bin/with-secrets
```

Update `~/first-fleet/test-launcher.toml` to add `[injector]` and `[injector.env]`:

```sh
cat <<EOF > ~/first-fleet/test-launcher.toml
path_first = ["$HOME/first-fleet/bin"]
pass = ["EXAMPLE_REGION"]

[env]
EXAMPLE_FIXED = "value"

[injector]
command = ["/bin/sh", "$HOME/first-fleet/bin/with-secrets"]
store = "$HOME/first-fleet/secrets.env"
store_variable = "EXAMPLE_STORE_FILE"

[injector.env]
EXAMPLE_REQUIRE_SECRETS = "1"

[opencode]
home = "$HOME/first-fleet/opencode"
required_secrets = ["EXAMPLE_API_KEY"]
optional_secrets = ["EXAMPLE_OPTIONAL_KEY"]

[opencode.env]
EXAMPLE_MODE = "check"
EOF
chmod 600 ~/first-fleet/test-launcher.toml
```

If you write this file by hand instead of through `cat <<EOF`, note that `injector.command` does
not expand `~/` in any element (and `/bin/sh` does not expand `~/` on its script argument): use
absolute paths in `command`. You can write `~/` in `store`, `path_first`, and `home`.

Run the launcher without passing `EXAMPLE_API_KEY`:

```sh
EXAMPLE_REGION=eu-west EXAMPLE_UNLISTED=drop-me SSH_AUTH_SOCK=/tmp/fake.sock \
  slimemold launch --config "$HOME/first-fleet/test-launcher.toml" opencode example/model none "$HOME/first-fleet/prompts/check.md" -- "hello"
```

```text
SSH_AUTH_SOCK=unset
EXAMPLE_REGION=set
EXAMPLE_FIXED=set
EXAMPLE_MODE=set
EXAMPLE_API_KEY=set
EXAMPLE_OPTIONAL_KEY=unset
EXAMPLE_UNLISTED=unset
EXAMPLE_STORE_FILE=set
EXAMPLE_REQUIRE_SECRETS=unset
```

What happened during the launch:

- **Before injection**, `with-secrets` received the always-passed caller variables, `HOME`, `PATH`,
  `pass`, `LC_*`, `[injector.env]` (`EXAMPLE_REQUIRE_SECRETS`), and `store_variable`
  (`EXAMPLE_STORE_FILE`). It did **not** receive `TMUX`, `TMUX_PANE`, `[env]`, or `[opencode.env]`.
- **After injection**, Slime Mold checked that the launcher file, the arguments, and
  `EXAMPLE_STORE_FILE` had not changed, dropped `EXAMPLE_REQUIRE_SECRETS`, kept
  `EXAMPLE_STORE_FILE`, and passed only the non-empty names from `required_secrets` and
  `optional_secrets` to the agent program.
- If the injector sets or changes a variable named in `pass` or starting with `LC_`, the agent
  program gets the injector's value.

You can leave out `store` and `store_variable` together if your injector has no single store file.
With a `store`, Slime Mold also accepts two optional guards:

- `forbidden_stores = ["/path/to/personal.enc"]`: refuses to use any listed file as `store`, even
  through another path or symlink.
- `forbid_caller_store = true`: also refuses a caller whose `store_variable` already names that
  same store. Leave it `false` (the default) if a launched agent may start another agent, because
  the launched agent inherits `store_variable`.

For spores running in the built-in `nono` sandbox, you can narrow an agent program's secrets per
spore profile with `secrets = ["NAME"]` under `[spore_sandbox.profiles.<name>]`. Without
`secrets`, a `nono` spore gets every secret listed for its agent program; `secrets = []` gives it
none (accepted only when `required_secrets` is empty, because every name in `required_secrets` must
still be included). See [Sandboxes and private projects](sandboxes-and-private-projects.md#2-turn-on-the-built-in-nono-sandbox).

<a id="sign-in-for-sandboxed-codex-workers"></a>

### Sign-in for sandboxed Codex spores

- **Provider key.** If the active custom model provider in Codex names an `env_key`, list that
  variable in `[codex].required_secrets` or `[codex].optional_secrets`. Include it in the profile's
  `secrets` list if you set one. The app-server uses the injected key and the spore's saved
  sign-in stays closed. If the allowed key is empty or missing after injection, the start fails
  and names the variable.
- **Saved sign-in.** For a profile without an allowed provider key, set `codex_auth_dir` under
  `[spore_sandbox.nono]` to an existing plain directory owned by the dispatching user with mode
  `0700`. Choose a directory that neither contains nor lies inside the shared Codex home, the
  checkout root or another write grant. Use a separate Codex sign-in there with
  `cli_auth_credentials_store = "file"`. `auth.json` must be an owned regular file with a single
  link, writable only by its owner. Codex can renew this sign-in for spores in that directory. If
  `codex_auth_dir` is missing, the start refuses and names the setting.

The ordinary Codex sign-in is closed to sandboxed Codex spores. Only the app-server receives
injected secrets. `save_login` is for Pi. See
[Add a Codex spore](sandboxes-and-private-projects.md#add-a-codex-spore) (and
[Codex spores in nono](../launcher.md#codex-spores-in-nono) for locking internals).

<a id="sign-in-for-sandboxed-antigravity-spores"></a>

### Sign-in for sandboxed Antigravity spores

- **Gateway.** When `AGY_LLM_GATEWAY_URL` is set for Antigravity, list `AGY_LLM_GATEWAY_API_KEY`
  under `[antigravity].required_secrets` or `optional_secrets` (and keep it in the profile's
  `secrets` list if you set one). Setting the URL without the key is refused, naming
  `AGY_LLM_GATEWAY_API_KEY`. In gateway mode, `antigravity_auth_dir` stays closed to the spore.
- **Saved sign-in.** Without a gateway URL, set `antigravity_auth_dir` under `[spore_sandbox.nono]`
  to an existing plain directory owned by the dispatching user with mode `0700`. Choose a directory
  that neither contains nor lies inside the shared Antigravity home, the checkout root or another
  write grant, and place a separate `antigravity-oauth-token` there (an owned regular file with a
  single link, writable only by its owner). Without the setting, the start refuses and names
  `spore_sandbox.nono.antigravity_auth_dir`.

The shared Antigravity home and its sign-in are closed to sandboxed Antigravity spores.
`antigravity_auth_dir` lets the spore replace `antigravity-oauth-token` on renewal; real OAuth
token renewal was **not** observed in trials. See
[Add an Antigravity spore](sandboxes-and-private-projects.md#add-an-antigravity-spore) (and
[Antigravity spores in nono](../launcher.md#antigravity-spores-in-nono)).

## 4. Check that a key arrived without printing it

Never run `env`, `printenv`, `set`, `export -p`, or `echo "$NAME"` to check a secret. A filter over
a full environment listing can still print another variable that holds a token.

Check one variable by its exact name instead:

```sh
[ -n "${EXAMPLE_API_KEY:-}" ] && echo set || echo unset
```

That prints `set` when the variable is present and non-empty, and `unset` otherwise, without ever
showing the value. Right after step 3, running it directly in your own shell prints `unset` because
`with-secrets` only injected `EXAMPLE_API_KEY` into the launched process, not your shell. Run it
inside the agent session in step 5 (or prepend `EXAMPLE_API_KEY=fake-value` in your shell to try
the snippet itself).

## 5. Use it for your agents

When you are ready to apply this to `~/.config/slimemold/launcher.toml`, add `[injector]`,
`[injector.env]`, `required_secrets`, and `optional_secrets` **all together** in one edit (or add
the injector first, then the required names). Do **not** put `required_secrets` into
`~/.config/slimemold/launcher.toml` before its source exists, or `gardener` will fail to start both
by hand and by the clock.

Keep your existing `path_first` and `[claude]` `home` lines from
[Getting started](getting-started.md), and keep `~/.config/slimemold/launcher.toml` at mode `600`
inside a mode `700` folder:

```toml
path_first = ["~/first-fleet/prefix/bin", "~/.local/bin", "/opt/homebrew/bin"]

[injector]
command = ["/bin/sh", "/Users/you/first-fleet/bin/with-secrets"]
store = "~/first-fleet/secrets.env"
store_variable = "EXAMPLE_STORE_FILE"

[injector.env]
EXAMPLE_REQUIRE_SECRETS = "1"

[claude]
home = "~/first-fleet/claude"
required_secrets = ["EXAMPLE_API_KEY"]
optional_secrets = ["EXAMPLE_OPTIONAL_KEY"]
```

Replace `/Users/you` with your home path, and swap in your real injector command, store path, and
key names when you move beyond the made-up example.

A running session keeps the environment it started with. End `gardener` and start it again (see
[End it and start it again](agents.md#end-it-and-start-it-again)), then ask it to run the check
from step 4:

```sh
bellhop send gardener 'Check whether EXAMPLE_API_KEY is set without printing its value, using [ -n "${EXAMPLE_API_KEY:-}" ] && echo set || echo unset.' --from me
```

Attach with `slimemold attach gardener` (leave with `Ctrl-B`, then `D`): it answers `set` without
ever reading or printing the key's value.

## When a start says a secret is missing

The exit status tells you which stage stopped the start:

| Exit | Meaning | Where it shows |
| --- | --- | --- |
| `1` | wrong arguments, missing or mismatched home, agent program not on `PATH`, missing or empty required secret, or an unsafe/forbidden/changed `store` | standard error |
| `69` | policy, installed runtime, or `launcher.toml` cannot be used (including bad permissions, unknown keys, or overlapping variable names) | standard error and one line in `hold_log` (default `$XDG_STATE_HOME/slimemold/launch-holds.log` when `XDG_STATE_HOME` is absolute, else `~/.local/state/slimemold/launch-holds.log`; holds before `launcher.toml` is read or caused by `launcher.toml` itself always go to that default path) |
| `75` | the clock is paused | standard error and one line in `hold_log` |
| other non-zero | the injector itself failed | the injector's own standard error and exit status |

Work through the matching symptom:

- **`slimemold launch: missing required secrets: EXAMPLE_API_KEY` (exit `1`).** The variable was
  unset or empty (`""`) when the launcher checked it. Without an injector, set it in the caller's
  environment. With an injector, check that the script reads `store_variable`, exports
  `EXAMPLE_API_KEY` with a non-empty value, and ends with `exec "$@"`. Also check spelling between
  your store, your injector, and `launcher.toml`.
- **`injector.store` or `store_variable` errors (exit `1`).** The exact message tells you what
  failed: `injector.store must be a regular file only its owner can write` (run `chmod 600`),
  `injector.store must not be a symlink`, `injector.store is a store this launcher must not use`
  (matched `forbidden_stores` or `forbid_caller_store = true`), or
  `<var> does not name the configured store` (the injector changed `store_variable`).
- **`cannot use the launcher file: ... variables with more than one source: ...` (exit `69`).**
  The named variable appears in more than one group (for example both `pass` and
  `required_secrets`). Remove it from every group except the one that should supply it.
- **Injector exits non-zero (for example `42`).** `slimemold launch` keeps the injector's exit code.
  Run the injector script directly with the same `store_variable` and `[injector.env]` values and a
  harmless command such as `true` at the end to see its error.
- **The remote Codex UI has no secrets.** This is intentional: only the Codex server receives
  secrets; the remote UI never runs the injector.
- **A running agent does not see a key you just added.** Sessions keep the environment they started
  with. End the agent and start it again after editing `launcher.toml`.

## What is passed on, in full

| Group | What gets set |
| --- | --- |
| Always passed from the caller (when set) | `USER`, `LOGNAME`, `SHELL`, `LANG`, `TERM`, `TMPDIR`, `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `XDG_STATE_HOME`, `XDG_CACHE_HOME`, `BELLHOP_RUNTIME_DIR`, `BELLHOP_HOOKLINESINKER`, and every variable whose name starts with `LC_` |
| Terminal pair | `TMUX` and `TMUX_PANE`, only when both are set |
| Set by the launcher | `HOME` (your account's home, except for Antigravity, which uses its own `home`), `PATH` (`path_first`, absolute entries from the caller's `PATH`, then `path_last`; default `path_last` is `/usr/bin`, `/bin`, `/usr/sbin`, `/sbin`), and `PRATFALL_RUN_LOG` (when applicable; omitted for forks, side sessions, invalid agent names, and permanent Antigravity launches whose launch record fails to write) |
| Configured homes | The home variable of every table in `launcher.toml` (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `PI_CODING_AGENT_DIR`), except `ANTIGRAVITY_HOME` (set for Antigravity itself, never passed to other programs) and `OPENCODE_CONFIG_DIR` (passed only when launching OpenCode). For Antigravity, `XDG_CONFIG_HOME`, `XDG_DATA_HOME` and `XDG_STATE_HOME` also default from your account's home even if unset in the caller |
| Identity and program flags | `SLIMEMOLD_LAUNCH_AGENT` and `SLIMEMOLD_LAUNCH_ID` (or `SLIMEMOLD_SIDE_SESSION=1` for a side session), spore join hints, Antigravity's `SLIMEMOLD_HOOK_PYTHON` and `SLIMEMOLD_ANTIGRAVITY_STARTUP`, and for OpenCode `OPENCODE_CONFIG_CONTENT` and `OPENCODE_DISABLE_*` |
| Your choices in `launcher.toml` | Variables named in `pass`, fixed values in `[env]` and `[<harness>.env]`, non-empty `required_secrets` and `optional_secrets`, and `store_variable` (if set) |

Everything else is dropped, including `SSH_AUTH_SOCK` and any key sitting in your shell that you
did not name. The remote Codex UI never receives secrets and never runs the injector command.
For `nono` spores, both Codex processes get the same private `CODEX_HOME`.

You cannot configure any of the 12 named always-passed caller variables, `HOME`, `PATH`,
`SSH_AUTH_SOCK`, `OPENCODE_CONFIG_CONTENT`, `PRATFALL_RUN_LOG`, `TMUX`, `TMUX_PANE`, the five home
variables, or any name starting with `SLIMEMOLD_` in `pass`, `[env]`, `[<harness>.env]`, secret
lists, `store_variable`, `[injector.env]`, or `[spore_sandbox.nono.env]`. Names starting with `LC_`
are refused in `required_secrets` and `optional_secrets` (they always pass from the caller).
`TMUX_TMPDIR` and `CLAUDE_CODE_SANDBOXED` are also reserved in `[spore_sandbox.nono.env]`. A
variable name can come from only one source across `pass`, fixed values (`[env]` and
`[<harness>.env]`), secrets across all agent programs, `store_variable`, and
`[spore_sandbox.nono.env]`. `[injector.env]` cannot overlap `pass`, secrets, or `store_variable`
either.

## Undo the example

If you ran step 5, **first** remove the `[injector]`, `[injector.env]`, `required_secrets`, and
`optional_secrets` lines from `~/.config/slimemold/launcher.toml` and restart `gardener` so it
never points at deleted files.

Then remove the temporary files created in steps 1 to 3:

```sh
rm -f ~/first-fleet/test-launcher.toml ~/first-fleet/secrets.env ~/first-fleet/bin/with-secrets ~/first-fleet/bin/opencode ~/first-fleet/prompts/check.md
```

Empty `~/first-fleet/bin` and `~/first-fleet/opencode` folders (and any lines written to
`launch-holds.log` if you triggered exit `69`) stay behind unless you remove them; keep
`~/first-fleet/prompts`, which holds `gardener`'s prompt.

## Where to go next

- [Agent programs](agent-programs.md): what differs between Claude Code, Codex, Pi, Antigravity and
  OpenCode, including home variables and login isolation.
- [Agents](agents.md): edit an agent's instructions, model, effort and memory.
- [All guides](README.md): the full list of user guides.
- [The launcher example](../launcher.example.toml): every key of `launcher.toml` with comments.
- [Launcher internals and wrapper API](../launcher.md) and
  [Configuration files](configuration-files.md#launchertoml): the three launch stages, custom
  wrappers, and complete key rules.
