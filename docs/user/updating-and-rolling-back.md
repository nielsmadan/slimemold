# Updating and rolling back

> [!WARNING]
> Slime Mold is pre-alpha. It runs on one Mac today, and commands, files and formats change without
> notice. Follow this page to try it out, not to depend on it.

At the end of this page you can see which version of Slime Mold you run and what changed, install a
new release or verified commit on `main`, check that it starts, go back to the previous version, and
prepare any rule or config files before rolling back across older versions.

The first half is the guide. Complete installer layout, options, verification rules, exit codes and
non-rule rollback details are in [In full](#in-full).

1. [Which version do I run, and what is new?](#1-which-version-do-i-run-and-what-is-new)
2. [Install the new version and check it](#2-install-the-new-version-and-check-it)
3. [Go back](#3-go-back)
4. [Before going back over several versions](#4-before-going-back-over-several-versions)
5. [Undo](#undo)

**You need:**

- an existing Slime Mold prefix (from step 2 of [Getting started](getting-started.md)) or, for a
  first install, an unpacked release source archive or trusted checkout;
- Python 3.13 or newer with `venv` and `ensurepip`;
- `git` (for commits on `main`) and HTTPS access to GitHub (and PyPI for hash-pinned build tools on
  `main`, unless you pass `--build-find-links`).

**Who types each command:** you type all `slimemold self` commands yourself. An administrator is
only needed when your prefix, `/etc/slimemold/clock.toml`, `/etc/slimemold/clock-service.toml` or
LaunchAgent plist is owned by `root` or a separate installation owner.

**Always pass `--prefix` (or both `--versions-dir` and `--bin-dir`).** `slimemold self` has no
default prefix: if you forget it, it exits `2` instead of touching another installation:

```text
slimemold self: pass --prefix or both --versions-dir and --bin-dir
```

Never combine `--prefix` with `--versions-dir` or `--bin-dir`.

> [!NOTE]
> These parts were tried on macOS in an empty throwaway home using a throwaway `--prefix`:
>
> - forgetting `--prefix` (exit `2` message above);
> - `slimemold self --prefix PREFIX install --main -- COMMIT` for two commits on `main`
>   (`c38ce4d9c92e4736737673199b9545ff94d502e3` and `f45a28525c90d37b12f3ffe0b3f15e00cca71e03`),
>   repeating `install` on the active commit, `status` (text and `--json`), `rollback --` twice,
>   `activate --`, `PREFIX/bin/slimemold --version` after each switch, and `deploy.log` (username
>   replaced with `you`).
>
> These parts were **not** run:
>
> - installing an exact release `VERSION` from GitHub releases, or offline builds with
>   `--build-find-links`;
> - invoking a pinned standalone `src/slimemold/install/` folder or
>   `previous/bin/slimemold self rollback --` after corrupting `current`;
> - rolling back a live clock service, rule files (`sync --rules-commit`), `provider back`,
>   `cycle start`, or draining an active `job` (described from source code).

## 1. Which version do I run, and what is new?

Check the running binary and the installer's recorded versions (replace `PREFIX` with your prefix,
such as `~/first-fleet/prefix`):

```sh
PREFIX/bin/slimemold --version
PREFIX/bin/slimemold self --prefix PREFIX status
```

```text
slimemold 0.6.2+f45a28525c90
slimemold: main-f45a28525c90 (rollback to main-c38ce4d9c92e)
```

For machine-readable output (including every installed directory, `complete`, `executable`,
`current`, `previous` and `bin_link`), add `--json`. `status` is read-only and creates no
directories.

Check the switch history in `PREFIX/tools/slimemold/deploy.log` (times are UTC; the second column
is `SUDO_USER` or your username, shown here as `you`; the first install prints `(was nothing)` and
logs `none -> ...`):

```text
2026-12-31T20:31:33Z you slimemold none -> main-c38ce4d9c92e
2026-12-31T20:31:57Z you slimemold main-c38ce4d9c92e -> main-f45a28525c90
```

Before updating, check what changed in the release notes / `CHANGELOG.md` (for a release) or
`git log OLD..NEW` (for a commit on `main`), and check whether any rule file or config key changed
since your current version.

## 2. Install the new version and check it

For a first-time install from a verified release source archive (`slimemold-VERSION.tar.gz`, checked
against the release's `SHA256SUMS`) or trusted checkout, run the standalone installer directly:

```sh
tar -xzf slimemold-VERSION.tar.gz
python3 -I -B slimemold-VERSION/src/slimemold/install \
  --prefix PREFIX \
  install -- VERSION
```

For an existing prefix, install a published release by passing `VERSION` (`MAJOR.MINOR.PATCH`) after
`--`. Install only versions listed under Releases on GitHub; a tag alone is not a release.

```sh
PREFIX/bin/slimemold self --prefix PREFIX install -- VERSION
```

For a verified commit on `main` (pass `--main` before `--`, and the full commit ID `COMMIT` or ref
after `--`; omit the target to install `origin/main`):

```sh
PREFIX/bin/slimemold self --prefix PREFIX install --main -- COMMIT
```

```text
slimemold now at main-f45a28525c90 (was main-c38ce4d9c92e)
```

If that version is already installed and complete, `install` reuses it without rebuilding or
downloading and reports:

```text
slimemold already at main-f45a28525c90
```

For `install --main` and `restore --main`, a full 40-character commit ID also works offline
when the complete installed version records that exact commit. A short ID, a ref, or no target
still fetches `origin/main`.

If running sessions still depend on an older installed version, append repeatable `--keep=VERSION`
arguments after `--` (for example `--keep=main-c38ce4d9c92e`) so pruning leaves that version on
disk.

**Check startup after every switch.** Static verification can accept a correctly labelled build
that still fails to start. Run `--version` as the account that runs Slime Mold:

```sh
PREFIX/bin/slimemold --version
```

```text
slimemold 0.6.2+f45a28525c90
```

If you run a fleet with a clock service, also run `slimemold selfcheck --json` and
`slimemold health --json` (see [Health, history and the watchdog](health-history-and-the-watchdog.md)).
Deploy a build that supports a new rule file **before** committing that rule file to your
definitions repository.

### Updating from `0.6.2`

Your `0.6.2` configuration files still load. These things work differently afterwards, and some need
a change from you:

- **The daily digest is a short summary.** It counts finished tasks and no longer names them. Most
  of what else it listed is now here:
  - What waits for you, and your plan: `slimemold work`. It reads tasks only from `work.toml`. If you
    have none, create it with your old `plan_command` as `list_command`; see
    [Connect your own task list](tasks-and-open-work.md#2-connect-your-own-task-list). Set
    `stale_after_days` there to mark tasks that nobody has updated for that many days.
  - Open pull requests, and those merged in the last 14 days: `slimemold pulls --json`.
  - Dependency updates that need you: `slimemold poll`, without `--apply`.
  - Providers that are out: `slimemold provider status`.

  The digest can now also say in words which features were delivered, what is likely next and which
  decisions are open. Set up a job for that and name it in `text_job`; see
  [Daily digest in full](alerts-and-the-daily-digest.md#daily-digest-in-full).

  Once you have updated and do not plan to go back, you can delete these keys, which no longer do
  anything: `next` and `rate_limit_sessions` in
  `digest.toml`, and `plan_command`, `surplus_command`, `owner_field` and `order_field` in its
  `[tasks]` table or in `digest-tasks.toml`.
- **Permanent Antigravity agents start without Antigravity's own terminal sandbox** if
  `launcher.toml` has no `permanent_settings`. To keep the sandbox setting of your Antigravity
  profile, set `permanent_settings = {}` under `[antigravity]`. With the sandbox on, these agents
  cannot end their own session with `slimemold exit`. See
  [Antigravity](agent-programs.md#antigravity).
- **With `[move]` in `pace.toml`, a subscription counts as used up at 99%,** not at 100%. Set
  `out_at = 100` under `[move]` to keep the earlier behaviour.
- **The usage report includes every agent program under `[homes]`,** also one that `[roots]` in
  `usage.toml` leaves out. To keep one out, give it an empty list under `[roots]`, such as `pi = []`.
- **`slimemold nudge` without `--as-clock` respects the recipient list.** If you have a list and a
  `[nudge]` member is missing from it, nobody is nudged. Add the member to `rules/recipients.toml`
  and install it with `slimemold sync --rules-commit`, or to `clock_recipients` in `config.toml` if
  you have no `recipients.toml`.
- **Options that had no effect, or only part of one, are refused with exit code `2`.** Change scripts
  that call:
  - `pace --json pin` or `pace --json unpin`;
  - `standards --json check` or `standards --json record`;
  - `restart` with `--force` or `--force-unseen` but without `--apply`;
  - `provider out` or `provider back` with `--no-session` but without `--force`;
  - `pr claim` with `--config` or `--state-dir`, for a repository with a `lead` in `poll.toml`;
  - `self status` with `--keep`.
- **Messages and help call a dispatched agent a "spore", not a "worker".** Change scripts that match
  that text. JSON keys such as `workers` and file names such as `worker-idle.toml` stay.

## 3. Go back

To switch offline back to `previous`:

```sh
PREFIX/bin/slimemold self --prefix PREFIX rollback --
PREFIX/bin/slimemold --version
```

```text
slimemold now at main-c38ce4d9c92e (was main-f45a28525c90)
slimemold 0.6.2+c38ce4d9c92e
```

**Note:** `rollback` swaps `current` and `previous`. Running `rollback --` a second time switches
you forward again:

```text
slimemold now at main-f45a28525c90 (was main-c38ce4d9c92e)
```

To jump straight to any complete installed version (offline):

```sh
PREFIX/bin/slimemold self --prefix PREFIX activate -- main-c38ce4d9c92e
PREFIX/bin/slimemold --version
```

```text
slimemold now at main-c38ce4d9c92e (was main-f45a28525c90)
slimemold 0.6.2+c38ce4d9c92e
```

**If `current` is broken or cannot start:**

- Use `previous` directly:
  `PREFIX/tools/slimemold/previous/bin/slimemold self --prefix PREFIX rollback --`
- Or unpack a verified release archive or trusted checkout and run the standalone installer:
  `python3 -I -B slimemold-VERSION/src/slimemold/install --prefix PREFIX rollback --` (or
  `install -- VERSION` if there is no working predecessor).

Check `PREFIX/bin/slimemold --version` again after recovery.

## 4. Before going back over several versions

This section matters only if you go back past the version in the **Since** column **and** use that
file or feature. `0.5.0` is the earlier baseline release; `0.6.2` is the current baseline release;
items marked "after `0.6.2`" are on `main`. When an older build's rules installer encounters a rule
file it does not accept, it refuses the whole commit (`refused rules entry`) or manifest
(`unknown managed files in manifest`) without changing anything.

**Three ways to prepare a rule file:**

- **Way A — take a rule file out** (for files the older build ignores, when you want rules installs
  to keep working there):
  1. Remove `rules/<file>` from your definitions repository (change nothing else under `rules/`).
  2. Delete the link `<file>` beside `config.toml`.
  3. On the newer build, run `slimemold sync --rules-commit FULL_COMMIT_ID` until it reports
     `<file>: forgotten (removed by hand, absent from commit)`.
- **Way B — turn it back into a file of your own** (for files the older build reads, but cannot read
  through a symlink):
  1. Remove `rules/<file>` from your definitions repository (change nothing else under `rules/`).
  2. Beside `config.toml`, copy the regular file and remove the link:
     `cp <file> <file>.hand && rm <file>`.
  3. On the newer build, run `slimemold sync --rules-commit FULL_COMMIT_ID` until it reports
     `<file>: forgotten (removed by hand, absent from commit)`.
  4. Move the copy back: `mv <file>.hand <file>`.
- **Way C — the older build is already running:**
  1. For `O_NOFOLLOW` files (`tasks.toml`, `work.toml`, `waiting.toml`, `leftover-alerts.toml`,
     `leftover-coverage-alerts.toml`, `worker-idle.toml`) and `digest.toml`, copy the file beside
     `config.toml` (`cp <file> <file>.hand`), make any key edits needed on the copy, and replace
     the link: `mv -f <file>.hand <file>` (restores `O_NOFOLLOW` readers immediately;
     `reviewed-merges.toml` already follows links).
  2. For `recipients.toml`, copy `clock_recipients` into `config.toml` and delete the link (and
     restore `clock_recipients` in `/etc/slimemold/clock.toml` if absent). The older build still
     cannot install rules while the manifest lists the file; roll forward to install rules again.

| File or feature | Since | What an older version does | Action |
| --- | --- | --- | --- |
| `rules/cleanup.toml` | after `0.6.2` | Ignores `cleanup.toml` and `cleanup/`; refuses it in commits/manifests | Way **A** |
| Codex spores in `nono` | after `0.6.2` | Refuses `codex_auth_dir` and Codex `"nono"` profiles | [Rolling back past Codex spore sandbox support](#rolling-back-past-codex-spore-sandbox-support) |
| `rules/tasks.toml` | `0.6.2` | Cannot read the link (logs `tasks-unread`); refuses it in commits/manifests | Way **B** (or **C**) |
| `rules/work.toml` | `0.6.2` | Fails on the link (`O_NOFOLLOW`: `work` unreadable, waiting list stalls, digest omits stalled tasks); refuses it in commits/manifests | Way **B** (or **C**) |
| `rules/waiting.toml`, `rules/leftover-alerts.toml`, `rules/leftover-coverage-alerts.toml`, `rules/worker-idle.toml`, `rules/reviewed-merges.toml` | `0.6.2` | First four fail with `ELOOP` (`O_NOFOLLOW`); all five refused in commits/manifests | Way **B** (or **C**) |
| `rules/digest.toml` (and `[tasks]`) | `0.6.2` | Refuses `[tasks]` (linked or hand-written); nudge with no file deletes `digest.json` | [Rolling back past `digest.toml`](#rolling-back-past-digesttoml) |
| Policy without `clock_recipients`, `rules/recipients.toml` | `0.6.2` | Refuses policy without a list; ignores `recipients.toml` (reads `config.toml`) | [Rolling back past `recipients.toml`](#rolling-back-past-recipientstoml-and-a-policy-without-a-list) |
| `rules/stalled-tasks.toml` (Poll rollback) | `0.6.2` | Ignores file, `poll-stalled-tasks.json` and `stalled-tasks.lock`; refuses it in commits/manifests | Way **A** |
| `alert-copies.toml`, `attached-idle.toml`, `pace.toml`, `ready-tasks.toml`, `red-reminders.toml`, `stale-pulls.toml`, `standards.toml`, `usage.toml` | `0.6.2` | Ignore the file and its state; refuse it in commits/manifests | Way **A** |
| `jobs/` (`at_once`, `after_job`) | `0.6.2` | Pre-jobs builds ignore `jobs/` and `job_*`; builds without `at_once`/`after_job` reject them | [Rolling back past `jobs/`](#rolling-back-past-jobs) |
| `releases.json`, `releases_at` in `digest.json` | after `0.6.2` | Ignores both: the digest has no `Released` section, and a digest sent there drops `releases_at` | Nothing required |
| `releases.toml` | after `0.6.2` | Ignore the file, `poll-releases.json` and `releases.lock`; refuse it in commits/manifests | Way **A** |
| `watches/` (`watches.toml`, `watches.sqlite3`) | `0.6.2` | Ignores file, `watches.sqlite3` and `watches.lock`; `slimemold watch` is absent | Nothing required |

Non-rule config keys (`[disk]`, `[notices]`, `[move]`, `ignored_status`, `program`, etc.) are
listed under [Non-rule rollback checks](#non-rule-rollback-checks) in [In full](#in-full).

## Undo

To undo an update in an existing prefix, switch back with `rollback --` or `activate --` (step 3).
Never delete a prefix you had before.

If you created a separate throwaway prefix only to try this page, delete only that folder:

```sh
rm -rf /path/to/trial-prefix
```

---

## In full

Complete reference facts from `src/slimemold/install/`. For contributor and site-wrapper details,
see [Installer internals](../install.md). For all guides and reference pages, see
[All guides](README.md).

### Prefix layout

With `--prefix P`, `--versions-dir` is `P/tools/slimemold` and `--bin-dir` is `P/bin`:

```text
<bin-dir>/
  slimemold -> <versions-dir>/current/bin/slimemold

<versions-dir>/
  .home/                         # isolated HOME for git and pip
  .cache/                        # isolated cache directory
  .src.git/                      # bare git cache for commits on main
  .lock/                         # atomic mkdir lock held during mutations
  deploy.log                     # UTC switch history
  current -> <version>           # relative symlink to active version
  previous -> <version>          # relative symlink to prior version
  <version>/
    bin/slimemold
    .slimemold-install-complete  # default completion marker (--complete-marker)
```

An existing `<bin-dir>/slimemold` symlink is atomically replaced to point through `current`; a
regular file or directory there is refused before switching `current`. Unrelated files and folders
inside `<versions-dir>` and sibling tools outside it are left alone. Each switch appends one UTC
line (`<ISO-8601Z> <SUDO_USER-or-user> slimemold <old-or-none> -> <new>`) to `deploy.log`.

### Fixed options, caller operands and actions

Fixed options go **before** the command and `--`; no abbreviations are accepted. Everything after
`--` accepts only `--keep=<version>` and (for `install`, `restore`, `activate`) one version or
commit operand:

- Location (required, mutually exclusive): `--prefix PATH`, or both `--versions-dir PATH` and
  `--bin-dir PATH`.
- Sources and runtime: `--python PATH` (Python 3.13+, not inside `--versions-dir`),
  `--build-requirements PATH`, `--complete-marker NAME`, `--repo OWNER/REPO` (required when running
  an unpacked standalone `src/slimemold/install/` folder with no `pyproject.toml` or installed
  metadata), `--github-url URL`, `--github-api-url URL`, `--git-url URL`, `--build-find-links DIR`
  (local wheelhouse for offline `main` builds), `--git PATH` (default: `git` in
  `/usr/bin:/bin:/usr/sbin:/sbin`).

Actions:

| Action | Network | Switches `current` | What it does |
| --- | --- | --- | --- |
| `install [--main] [-- [TARGET] [--keep=VER ...]]` | no for an already complete release or matching full commit | yes | Installs release `VERSION` (SHA-256, cross-checked against `SHA256SUMS` when published, plus zero runtime deps) or verified `main` commit (`origin/main` ancestry + `git archive` + hash-pinned `build-requirements.txt` + `ARCHIVED` check), verifies statically without running the target, marks complete, switches `current`, logs, prunes |
| `restore (--main [-- TARGET] \| -- TARGET)` | no for an already complete release or matching full commit | no | Materializes and verifies a version without changing `current`, `previous`, `bin/slimemold` or `deploy.log`, and without pruning (`TARGET` is required unless `--main` is passed) |
| `activate [-- VER [--keep=VER ...]]` | no | yes | Switches offline to an already-installed complete version (`VERSION`, `VERSION-pre`, or `main-<12hex>`) |
| `rollback [-- [--keep=VER ...]]` | no | yes | Switches offline back to `previous` (if complete) |
| `status [--json]` | no | no | Read-only; creates no directories; prints current, previous and installed versions |

### Retention, locking, environment and exit codes

- **Retention (pruned on switch):** keeps `current`, `previous`, every `--keep=VERSION` pin, every
  version active in `deploy.log` within the last 48 hours, and the newest complete builds up to 3
  total non-pinned/non-recent builds (including `current` and `previous`). Incomplete directories
  without the completion marker are pruned unless protected. Each pruned directory's completion
  marker is unlinked first.
- **Environment isolation:** sets `umask 022`, `PATH=/usr/bin:/bin:/usr/sbin:/sbin`,
  `HOME=<versions-dir>/.home`, `XDG_CACHE_HOME=<versions-dir>/.cache`, ignores caller git/pip
  configs and proxies, uses compiled-in system TLS trust roots, and reads only `SUDO_USER` for
  `deploy.log`.
- **Locking and interruption:** atomic `mkdir` at `<versions-dir>/.lock` (never steals an existing
  lock; remove it manually after a `SIGKILL` once no writer runs, and the next `install` or
  `restore` cleans up abandoned `.work.*` directories and rebuilds unprotected incomplete targets).
  `SIGINT`/`SIGTERM`/`SIGHUP` are deferred across the `current`/`previous`/`deploy.log` switch;
  pre-switch failures clean up partial directories and leave `current` intact.
- **Exit codes:** `0` done; `1` operational/verification/lock/filesystem error (stderr says if
  `current` already switched); `2` invalid arguments/option/version/pin (`current` unchanged); `130`
  interrupted (stderr names active version if switched).

See [Installer internals](../install.md) for the site-wrapper form and pinned standalone installer
setup.

### Rolling back past `digest.toml`

Older builds refuse a `[tasks]` table in `digest.toml` (whether linked or hand-written): they send
no digest and log an error. A `nudge` that finds no `digest.toml` deletes `digest.json`. On the
build that installed it:

1. Pause the clock (or stop the service that runs `nudge`) and let any running nudge finish.
2. Copy the `[tasks]` keys into `digest-tasks.toml`, copy `digest.toml` to `digest.toml.hand`, and
   remove the link `digest.toml`.
3. Remove `rules/digest.toml` from your definitions repository (nothing else changed under `rules/`)
   and run `slimemold sync --rules-commit FULL_COMMIT_ID` until it reports `forgotten`.
4. Remove `[tasks]` (and `rate_limit_sessions` if predated) from `digest.toml.hand`, and remove
   `surplus_command` from `digest-tasks.toml` (and `digest.toml.hand` if present) if the older build
   predates it, then move it back: `mv digest.toml.hand digest.toml`.
5. Keep `digest.json`, `digest-tasks.json` and `digest-tasks-day`, deploy the older build, and resume
   the clock.

When rolling forward again to reinstall `rules/digest.toml`, pass `--overwrite-rules` because the
hand-written file no longer matches.

### Rolling back past `recipients.toml` and a policy without a list

An older build refuses an `/etc/slimemold/clock.toml` without `clock_recipients` (service runs fail
and `policy start-check` returns `unavailable`), and a build that does not accept
`rules/recipients.toml` ignores that file and reads `clock_recipients` from `config.toml` instead:

1. If `/etc/slimemold/clock.toml` has no `clock_recipients`, have the administrator add it back
   naming the agents in `recipients.toml`. Verify with `slimemold policy start-check --json` and
   `slimemold tick --as-clock`.
2. Copy `clock_recipients` into `config.toml` (above its first `[table]` header).
3. Remove `rules/recipients.toml` from your definitions repository, delete the `recipients.toml`
   link beside `config.toml`, and run `slimemold sync --rules-commit FULL_COMMIT_ID` on the newer
   build until it reports `forgotten`.
4. Verify with `slimemold tick --as-clock`, then deploy the older build.

When rolling back past `recipients.toml`, `digest.toml`, `tasks.toml` and `work.toml` together on
the build that installed them:

1. Pause the clock (or stop the service that runs `nudge`) and let any running nudge finish. If
   `/etc/slimemold/clock.toml` has no `clock_recipients`, have the administrator put it back now.
2. Copy the whole `clock_recipients` entry of `recipients.toml` into `config.toml` (above its first
   `[table]` header).
3. In **one** commit in the definitions repository, remove `rules/recipients.toml`,
   `rules/digest.toml`, `rules/tasks.toml` and `rules/work.toml` (those that are installed), and
   change nothing else under `rules/`.
4. Beside the sync config, keep regular copies and remove the links: `cp <file> <file>.hand && rm <file>`
   for each of `digest.toml`, `tasks.toml` and `work.toml` (copying `[tasks]` from `digest.toml`
   into `digest-tasks.toml`), and `rm recipients.toml`.
5. Run `slimemold sync --rules-commit FULL_COMMIT_ID` once until every removed file reports
   `forgotten`.
6. Remove `[tasks]` (and `rate_limit_sessions` if predated) from `digest.toml.hand` and
   `surplus_command` from `digest-tasks.toml` if predated, then move `digest.toml.hand`,
   `tasks.toml.hand` and `work.toml.hand` back into place.
7. Deploy the older build, resume the clock, and run `slimemold tick --as-clock` to confirm it finds
   its list.

### Rolling back past installed `tasks.toml`, `work.toml` or link-unfollowing rule files

An older build that does not accept `rules/tasks.toml`, `rules/work.toml`, `rules/waiting.toml`,
`rules/leftover-alerts.toml`, `rules/leftover-coverage-alerts.toml` or `rules/worker-idle.toml`
refuses a commit holding them (`refused rules entry`) and a manifest listing them
(`unknown managed files in manifest`), and cannot read their installed links (`O_NOFOLLOW` / `ELOOP`
on `work.settings`, `waiting.names`, `leftover_alerts.enabled` and `poll_idle.settings`;
`reviewed_merges.load_label` already follows links). Before rolling back on the build that installed
them:

1. Commit the removal of those files from `rules/` and change nothing else under `rules/`.
2. Beside the sync config, keep a regular copy and remove each link:
   `cp <file> <file>.hand && rm <file>`.
3. Run `slimemold sync --rules-commit FULL_COMMIT_ID` until each reports
   `<file>: forgotten (removed by hand, absent from commit)`.
4. Run `mv <file>.hand <file>` for each file, then deploy the older build.

If the older build is already running, `cp <file> <file>.hand && mv -f <file>.hand <file>` restores
reads immediately for `tasks.toml`, `work.toml` and the four `O_NOFOLLOW` readers (`waiting.toml`,
`leftover-alerts.toml`, `leftover-coverage-alerts.toml`, `worker-idle.toml`); roll forward to
install rules again.

### Rolling back past `jobs/`

Builds from before jobs ignore `jobs/` and all `job_*` tables (an in-flight job session calling
`slimemold job finish` fails). Builds that know jobs but not `at_once` or `after_job` reject those
job definitions; a watcher of a still-active `at_once` run fails its item with
`job definition unavailable`.

1. Make the job's trigger print `[]`.
2. Wait until `slimemold job show <name>` lists no active run.
3. Deploy the older build and remove the job's definition until rolling forward again.

Do **not** reuse the same job name with `at_once` removed on a build that knows jobs but not
`at_once`: it picks the latest result without checking which item it belonged to, so one project's
result can go to the default project.

`after_job` adds no SQLite tables or columns (`dispatch.sqlite3` stays unchanged). Per-item runs
add `item_key` and `project` columns on `job_runs` and widen `job_error_alerts.kind`'s `CHECK` to
include `item` alongside `definition` and `trigger`; older builds keep reading and writing every
table, their kinds being a subset. If `leftover-alerts` is enabled when rolling back to a build from
before jobs, it may flag a finished-unclosed job session after 6 hours because the watcher is no
longer present to clean up or record its exit.

<a id="rolling-back-past-codex-worker-sandbox-support"></a>

### Rolling back past Codex spore sandbox support

Older builds refuse both `codex_auth_dir` and Codex profiles that select `"nono"`. Prepare on the
current build before switching versions.

1. Stop submitting and scheduling work for the affected Codex profiles. Let queued and running
   work finish on the current build, then verify spore exit and clean up their private homes and
   checkouts through the usual close or retirement flow. See
   [Ending, closing and automatic cleanup](spores-and-levels.md#ending-closing-and-automatic-cleanup).
2. Remove those Codex entries from `[spore_sandbox.profiles]` and remove `codex_auth_dir` from
   `[spore_sandbox.nono]`. Keep the settings for other harnesses that the older build supports.
3. Switch versions and keep dispatch stopped for the affected profiles. A profile without a
   sandbox entry starts unsandboxed.

### Non-rule rollback checks

In addition to the rule files above, check these config keys and state files before rolling back
past the version that added them:

- **`slimemold launch` and `program` (after `0.6.2`), `launcher_file` and `[fork]` (`0.6.2`):**
  `0.6.2` and older need `wrapper_dir` and `fleet-<harness>` wrappers and refuse `program`.
  `0.5.0` and older also refuse `launcher_file` and `[fork]`. First turn off
  [managed starts](agents.md#managed-start) and remove every `managed_start` key from `agent.toml`.
  Then remove what the older build refuses, set `wrapper_dir`, restore the wrappers, and run
  `slimemold sync`. Keep a runtime on disk while a session started from it still runs.
- **Shorter `[antigravity_spore]` (after `0.6.2`):** older builds refuse the table without `home`,
  `bootstrap_python` and `native_entry`. Add all three before rolling back.
- **Subscriptions without windows in `pace.toml` (after `0.6.2`):** older builds refuse one with
  neither `weekly` nor `monthly`. Before rolling back, write out all its windows, `short` included,
  because the defaults apply only while none is set; see
  [Usage and limits](usage-and-limits.md).
- **`[nudge].message` (after `0.6.2`):** older builds refuse this key; remove it from
  `config.toml` before rolling back.
- **Antigravity (`0.6.2`):** older builds refuse `harness = "antigravity"` and `homes.antigravity`.
- **Antigravity launcher defaults (after `0.6.2`):** before switching to a build that requires
  explicit settings, restore `startup_hook` under `[antigravity]` in `launcher.toml` with the exact
  SessionStart command from the installed hooks. Restore `[antigravity.required_settings]` with
  `enableTerminalSandbox = true` and `[antigravity.env]` with `AGENT_HARNESS = "antigravity"` and
  `AGY_CLI_DISABLE_AUTO_UPDATE = "true"` if you relied on those defaults. For a build that supports
  `[antigravity.permanent_settings]`, set `enableTerminalSandbox = false` there to retain self-exit.
  Remove that table before switching to a build that predates it.
- **`APPROVAL.md` (`0.6.2`):** older builds omit it silently from rendered prompts; check prompts
  after rolling back.
- **`restart_only_idle` and `keepalive` (`agent.toml`):** older builds refuse `restart_only_idle`,
  `only_idle` schedule rows, and more than one job per agent; remove and re-sync first.
- **`[codex].trusted_clone_roots`:** older builds reject unknown keys under `[codex]`; remove it
  from `launcher.toml` before rolling back. Removing it stops future writes without revoking
  existing `[projects.*]` trust entries in `CODEX_HOME/config.toml`.
- **Supervised clock service (`clock-service.toml`):**
  - *To an earlier supervised build:* remove `replaces` and `[jobs.models]` from
    `clock-service.toml` if the older build predates them (older builds reject unknown keys and
    tables; `models.json` stays readable). Then switch `current` back; the running supervisor drains
    and `launchd` starts the older build.
  - *To a pre-supervisor build:* check both `user/$(id -u)/<label>` and `gui/$(id -u)/<label>`
    with `launchctl print ... >/dev/null 2>&1` (discarding output so nothing is disclosed; an older
    Background job may still be loaded in `gui/$(id -u)`). Run `launchctl bootout` in every domain
    that returned `0` (both if duplicated), verify with the same `launchctl print` checks that
    neither domain still has it (`113` not found, or `112` for an absent `gui` domain without a
    desktop login), then remove the supervised plist (so only one clock plist remains), restore the
    legacy `.slimemold-tick` plist (and any standalone `resources` / `waiting serve` plists), switch
    `current` back, and run `launchctl bootstrap` in the target domain (`user/$(id -u)` for
    `Background`, `gui/$(id -u)` for `Aqua`) on the restored plists **before** expecting `KeepAlive`
    to run cleanly.
- **`strengths.toml` and `strength` (`0.6.2`):** run `slimemold provider back` for every out
  provider, remove `strength`, run `slimemold sync`, remove `provider-out.json` if present, and
  remove `provider-out.engines.json` before rolling back past it. Run `slimemold cycle start` if
  `cycle.waiting.json` exists.
- **`resources.toml` `[disk]` (`0.6.2`):** older builds refuse `[disk]`; remove the table (and in
  `rules/resources.toml`) before rolling back. Unload any separate 60-second `resources sample` job
  before reverting to a build without `resources sample`.
- After upgrading, [usage](usage-and-limits.md#daily-usage-in-full) includes configured homes
  omitted from `[roots]`. To keep a harness out, set its entry to `[]` before the next refresh.
  Older builds reject `[]`. Before rolling back, remove those entries and add each default root
  you use to `[roots]` in `usage.toml`.
  For a managed rule, update `rules/usage.toml` and install the revision with `sync --rules-commit`.
- **`usage.toml` `[agent_groups]`:** older builds with `usage.toml` refuse the unknown table
  (`usage report` reads `unreadable` while present); remove it (and from `rules/usage.toml` if
  rule-managed) and re-sync before rolling back past it.
- **`pace.toml` (`[notices]`, `[move]`, `[move].out_at`, `[use_up]`, `monthly`, `surplus`, `surplus_end`, `reserve`):** older builds reject
  unknown keys/tables; remove them (and let one applied tick run after removing `monthly` so
  `pace.json` drops `monthly_figures`; run `slimemold sync` after removing `[move]`). Also note
  that the default for `[move].out_at` changed from `100` to `99`; set `out_at = 100` to keep the
  earlier behaviour, or raise `out_at` if `[use_up].leave` is below `100 - out_at`.
- **`poll.toml` (`commit_emails`, `ignored_status`, `ignored_workflows`):** older builds refuse the
  whole `poll.toml` on an unknown key; remove them before rolling back.
- **`work.toml` (`push_tag` (after `0.6.2`), trial answers, `link_field`):** remove `push_tag` and
  trial-answer keys (`confirm_tag`, `asked_by_field`, `detail_field`, `answer_command`,
  `answer_fallback`) and let a fresh waiting list drop `"confirm"` before rolling back.
- **`waiting-snoozes.json` 1,000-character limit (after `0.6.2`):** older builds cut hold reasons to
  200 characters, so a snooze on a longer reason may end once after rolling back.
- **`worker-idle.toml` (`silent_minutes`) and `ready-tasks.toml` (`[pace]`):** remove explicit
  `silent_minutes` or `[pace]` before rolling back to builds without them.
- **`ready-tasks.toml` (`[pace].dispatch_high`):** older builds refuse the whole file, so no
  ready-task notice goes out. Replace the key with `slow` and `stop`, or remove `[pace]`, before
  rolling back. The ledgers stay readable; a task that was waiting for room is announced once more.
- **In-flight restart:** finish an interrupted `slimemold restart` first; older builds ignore
  `restart.json`. For Codex agents, run `prepare-rollback` (see [`codex-restart.md`](../codex-restart.md)).
- **`/etc/slimemold/restart.toml`:** lives outside `/etc/slimemold/clock.toml`, so older builds
  ignore it instead of rejecting an unknown key. After rolling back, listed agents revert to the
  terminal-only rule; remove the file if you no longer want the grant when upgrading again.
- **Five-part digest keys (`markdown`, `text_job`, `asked_field`, `asked_value`):** older builds
  reject these keys in `digest.toml` (and `asked_field`/`asked_value` in `digest-tasks.toml`), and
  require `plan_command`, `owner_field`, and `order_field` in `[tasks]` / `digest-tasks.toml`.
  Remove the new keys and either restore those three required keys or remove `[tasks]` /
  `digest-tasks.toml` before rolling back. Older builds ignore `last_at`, `merges_at`,
  `pending.drafted_at`, `pending.merges_at`, and `pending.markdown` in `digest.json`, so existing
  state files remain readable. Note that new drafts clear `digest.json["seen"]` to `{}` while
  leaving any old `reviewed-merges.json` on disk, so rolling back after a digest runs on this
  build can cause an older build to re-report queued merges and recent events once.
- **`digest.toml` (`[kinds]`):** older builds refuse the whole file, so no digest goes out. Remove
  `[kinds]` before rolling back, and have `text_job` stop writing its `kinds` block, which older
  builds print as text. `digest.json` and `digest-tasks.json` keep their format.
- **Saved digest in two messages:** let it go out before rolling back so the older build does not
  drop the report.

See [Commands](commands.md#self) and [Configuration files](configuration-files.md) for full lookup
entries.
