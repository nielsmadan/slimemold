# Housekeeping

> [!WARNING]
> Slime Mold is pre-alpha. It runs on one Mac today, and commands, files and formats change without
> notice. Follow this page to try it out, not to depend on it.

At the end of this page you can see what fills your disk and delete only what is safe (`cleanup`),
check whether there is room for a build and what uses the memory (`resources`), and track all your
repositories against the same checks (`standards`). The files you create stay in
`~/.config/slimemold/` and your trial folder until you remove them in [Undo](#undo).

The first half is the guide. Complete key tables, recognized build outputs, safety checks, JSON
contracts and rollback notes are in [In full](#in-full).

1. [What fills my disk?](#1-what-fills-my-disk)
2. [Let cleanup delete, and protect a folder](#2-let-cleanup-delete-and-protect-a-folder)
3. [Is there room for a build, and what uses the memory?](#3-is-there-room-for-a-build-and-what-uses-the-memory)
4. [One check for all repositories](#4-one-check-for-all-repositories)
5. [Undo](#undo)

**You need:**

- the setup from steps 1 to 6 of [Getting started](getting-started.md), with `~/first-fleet` in
  place and `slimemold` on your `PATH` (for `cleanup`, a build from `main` after `0.6.2`);
- for `cleanup`: `lsof`, `ps` and [Hooklinesinker](https://github.com/nielsmadan/hooklinesinker)
  on the machine, plus `GH_TOKEN_<OWNER>` or `GH_TOKEN` in the environment when checking GitHub pull
  requests for worktrees; for the daily scheduled run, `poll.toml` and the clock service (see
  [Schedules and the clock](schedules-and-the-clock.md));
- for `resources`: no config file is needed to sample `/`; `resources.toml` is only needed for disk
  limits, build gates and monitor wakes;
- for `standards`: Python 3 (or any executable that prints the JSON described in step 4).

**Who types each command:** you type all the commands in this guide. An agent can also run the
read-only commands (`cleanup report`, `resources disk`, `resources status`, `resources history`,
`resources inspect`, `standards`) and `standards record` when it judges a repository.
`cleanup run` without `--apply` deletes nothing, but still creates `cleanup.lock`, writes a run
record under `<state_dir>/cleanup/runs/`, and appends `cleanup-run` to `history.sqlite3`. An
administrator is only needed for `/etc/slimemold/resource-cleanup.toml` (stop authority for the
resource monitor) and the clock service files. Do **not** run `resources register-exclusive`,
`resources adopt`, `resources follow` or `resources defer` by hand: those belong to a supervisor or
a bound monitor session and always use the account's real clock state.

If `~/.config/slimemold` belongs to a fleet you depend on, back up any existing `cleanup.toml`,
`resources.toml` or `standards.toml` before following steps 1 to 4, or write the files into a
separate folder and pass `--config FILE` and `--state-dir DIR` to `cleanup`, `resources` (`sample`,
`status`, `history`) and `standards` (`resources disk` accepts `--config` only). The commands below
use the defaults (`~/.config/slimemold/` and `~/.local/state/slimemold/clock`). If
`~/.config/slimemold` does not exist yet, run `mkdir -p ~/.config/slimemold` first.

> [!NOTE]
> Everything with output on this page was run on macOS with Slime Mold from `main`. These parts were
> **not** run:
>
> - deleting a Git worktree after a merged or closed GitHub pull request (`cleanup` uses a fixed
>   GitHub URL in code, so without a real GitHub repository and token every worktree stops at
>   `github_unavailable`); described from `src/slimemold/diagnostics/cleanup_git.py`,
>   `cleanup_github.py`, `cleanup_run.py` and their tests;
> - `cleanup` started daily by the clock after `slimemold poll --as-clock --apply`;
> - `cleanup` deleting a `scratch_roots` folder old enough to pass its arrival-time check, or a
>   `quarantine` exact target;
> - `resources inspect`, monitor wakes via `resources.toml`, memory-pressure `top` snapshots, and
>   `/etc/slimemold/resource-cleanup.toml` stop authority;
> - `resources register-exclusive`, `resources adopt`, `resources follow` and `resources defer`
>   (they use the account's real clock state and bindings; described from code and reference only).

## 1. What fills my disk?

`slimemold cleanup` finds finished linked Git worktrees and recognized old build output using
fixed rules (no model is asked). It starts in dry-run mode and only lists what it would delete.

First create a throwaway folder with made-up clones, worktrees and build folders so you can try it
safely (`cd ... && pwd -P` resolves macOS's `/var` -> `/private/var` symlink so `cleanup` accepts
the path; replace `/path/to/trial` with the path printed):

```sh
C="$(cd "$(mktemp -d)" && pwd -P)"
mkdir -p "$C/origin" "$C/clones" "$C/work/widget" "$C/scratch/old-app/target/debug" "$C/exact/target/debug"
git -C "$C/origin" init -q -b main
echo "hello" > "$C/origin/README.md"
git -C "$C/origin" add README.md
git -C "$C/origin" commit -qm "init"
git clone -q "$C/origin" "$C/clones/widget"
git -C "$C/clones/widget" remote set-url origin "https://github.com/acme/widget.git"
git -C "$C/clones/widget" worktree add -q -b task-1 "$C/work/widget/task-1" origin/main
for t in "$C/scratch/old-app/target" "$C/exact/target"; do
  dd if=/dev/zero of="$t/debug/app" bs=1024 count=20 2>/dev/null
  printf "Signature: 8a477f597d28d172789f06886806bc55\n" > "$t/CACHEDIR.TAG"
  printf "{}" > "$t/.rustc_info.json"
done
echo "$C"
```

Create the smallest `~/.config/slimemold/cleanup.toml` (all paths must be absolute, with no `~`, no
`..`, and no symlink along the path to a root; replace `/path/to/trial` with the path printed
above):

```toml
mode = "dry_run"
work_roots = ["/path/to/trial/work"]
clone_roots = ["/path/to/trial/clones"]
scratch_roots = ["/path/to/trial/scratch"]
worktree_min_age_hours = 1
scratch_min_age_hours = 1
```

Run the dry run. Unset any GitHub tokens in this shell first; otherwise your token is used to ask
GitHub about a made-up repository:

```sh
unset GH_TOKEN GH_TOKEN_ACME
slimemold cleanup run
```

```text
Would delete: 0
Kept: 2
  28.0 KiB  /path/to/trial/scratch/old-app/target  too_recent, idle 0 h
  8.0 KiB  /path/to/trial/work/widget/task-1  too_recent, idle 0 h
Would delete in total: 0 B
```

How to read the list:

- **`Would delete` / `Deleted`:** folders that passed every check and their allocated disk size.
- **`Kept`:** largest first, with the reason and how many hours passed since the last change
  (`idle N h`). Even if you backdate file timestamps inside `scratch_roots`, a newly created or
  moved folder stays `too_recent` until its arrival time is older than `scratch_min_age_hours`.
- **`github_unavailable`:** when an unlocked worktree is old enough and no `GH_TOKEN_<OWNER>` or
  `GH_TOKEN` is set, the dry run keeps it and says (idle hours depend on when the worktree last
  changed):

  ```text
  Kept: 2
    28.0 KiB  /path/to/trial/scratch/old-app/target  too_recent, idle 0 h
    8.0 KiB  /path/to/trial/work/widget/task-1  github_unavailable (no GitHub token for acme/widget: set GH_TOKEN_ACME or GH_TOKEN), idle 72 h
  ```

- **`in_use_unknown`:** if `ps`, `lsof`, Hooklinesinker or launch records cannot be read (for
  example inside an OS sandbox that blocks `/bin/ps`), cleanup exits `1` and deletes nothing.

**What `cleanup` never deletes:**

- clones under `clone_roots` (only a removed worktree's own entry under `.git/worktrees` goes);
- Git branches (even after removing a worktree);
- locked worktrees, dirty/untracked/staged worktrees, worktrees with unsaved commits, submodules or
  content filters, or any worktree with an open pull request or no matching merged/closed pull
  request;
- unrecognized ignored files (such as `.env`, notes, `.next/` or `.tox/`);
- anything open in a process, in a live session's working directory, referenced by a live launch
  record, named in an open dispatch attempt, linked on `PATH`, or at an `unsupported_path`
  (non-ASCII, non-printable or containing `\`);
- a shared temporary folder such as `/tmp` or `$TMPDIR` (`cleanup` refuses it as a root:
  `scratch_roots must not be a shared temporary directory`; a private subfolder created with
  `mktemp -d` inside `/tmp` is accepted).

## 2. Let cleanup delete, and protect a folder

Deleting takes **both** `mode = "apply"` in `cleanup.toml` **and** either `--apply` on the command
line or the clock's daily start. Trying `--apply` while `mode = "dry_run"` fails with exit `1`:

```text
slimemold cleanup run: --apply needs mode = "apply" in cleanup.toml
```

To protect a worktree regardless of its pull request state, lock it with Git:

```sh
git -C /path/to/trial/clones/widget worktree lock \
  --reason "keeping this branch" \
  /path/to/trial/work/widget/task-1
```

To try a real deletion safely right now, add the synthetic `exact/target` folder as an
`[[exact_targets]]` entry (pinned by device and inode from `stat -f '%d %i'`), which ignores age:

```sh
stat -f '%d %i' /path/to/trial/exact/target
```

Update `~/.config/slimemold/cleanup.toml` with `mode = "apply"` and the two numbers printed by
`stat`:

```toml
mode = "apply"
work_roots = ["/path/to/trial/work"]
clone_roots = ["/path/to/trial/clones"]
scratch_roots = ["/path/to/trial/scratch"]
worktree_min_age_hours = 1
scratch_min_age_hours = 1

[[exact_targets]]
path = "/path/to/trial/exact/target"
dev = 16777234
ino = 123456
kind = "cargo_target"
```

Always check the dry run first (plain `cleanup run` stays a dry run even when `mode = "apply"`),
confirm every listed path is one you expect, then run `--apply`:

```sh
slimemold cleanup run
slimemold cleanup run --apply
```

```text
Deleted: 1
  28.0 KiB  /path/to/trial/exact/target  exact_target
Kept: 2
  28.0 KiB  /path/to/trial/scratch/old-app/target  too_recent, idle 0 h
  8.0 KiB  /path/to/trial/work/widget/task-1  locked_worktree, idle 0 h
Deleted in total: 28.0 KiB
```

Running `--apply` again reports `Already gone: /path/to/trial/exact/target`. Summarize saved runs
with `cleanup report` (read-only; `--days` defaults to `14`, up to `90`; timestamps use your local
time zone):

```sh
slimemold cleanup report --days 14
```

```text
Last 14 days: 2 runs
  1 applied, 0 unfinished, 0 with errors
Deleted: 1 (28.0 KiB)
Latest run: 2026-12-31 21:35+01:00 (apply)
Deleted: 0
Kept: 2
  28.0 KiB  /path/to/trial/scratch/old-app/target  too_recent, idle 0 h
  8.0 KiB  /path/to/trial/work/widget/task-1  locked_worktree, idle 0 h
```

**Let the clock run it once a day:** add `at` (24-hour `HH:MM`) and `zone` (IANA name, default
`UTC`) **above** `[[exact_targets]]` in `cleanup.toml` (in TOML, keys written after a table header
belong to that table):

```toml
mode = "apply"
at = "04:30"
zone = "Europe/Berlin"
work_roots = ["/path/to/trial/work"]
clone_roots = ["/path/to/trial/clones"]
scratch_roots = ["/path/to/trial/scratch"]
worktree_min_age_hours = 1
scratch_min_age_hours = 1

[[exact_targets]]
path = "/path/to/trial/exact/target"
dev = 16777234
ino = 123456
kind = "cargo_target"
```

The clock starts cleanup after the first applied service poll (`slimemold poll --as-clock --apply`)
at or after `at`, because the poll job holds the GitHub token. Without `poll.toml` and the clock
service (see [Schedules and the clock](schedules-and-the-clock.md)), the daily run never starts.
Add `--dry-run` whenever you run by hand to override `mode = "apply"`.

**Moving to your own folders:** replace the trial roots with your real `work_roots`, `clone_roots`
and `scratch_roots`, remove the `[[exact_targets]]` block, and raise `worktree_min_age_hours` and
`scratch_min_age_hours` to your preferred values (defaults are `24` and `48`). Leave
`mode = "dry_run"` for a few days and read `slimemold cleanup report` to check every path it would
delete before switching to `mode = "apply"`.

## 3. Is there room for a build, and what uses the memory?

Create `~/.config/slimemold/resources.toml` with disk warning limits and build tiers (`monitor` is
required even if you only use `resources disk`):

```toml
monitor = "gardener"

[disk]
path = "/"
available_warning_gib = 100
free_floor_gib = 15
window_seconds = 300

[[disk.build_tiers]]
start_free_gib = 30
stop_free_gib = 20
start_available_gib = 120
stop_available_gib = 100

[[disk.build_tiers]]
start_free_gib = 60
stop_free_gib = 40
start_available_gib = 200
stop_available_gib = 160
```

Check the volume right now (read-only; writes nothing and frees no space):

```sh
slimemold resources disk
```

```text
/: 412.5 GiB free, unknown available, 926.4 GiB total
Disk: no limit crossed
Builds: another may start: while fewer than 2 run; may keep running: 2
```

Inside a sandbox or on some external volumes macOS cannot report purgeable space, so `available`
shows `unknown` (`available_known: false`). Build scripts can ask via exit code:

```sh
slimemold resources disk --check-start --running 0
slimemold resources disk --check-running --slot 1
```

Both print `Answer: start` / `Answer: keep running` and exit `0` when there is enough space, `75`
when space is short or all tiers are busy (wait before starting; stop the running build), and `1`
when the answer is unknown (keep waiting before starting; **never** stop an active build on `1`).

To sample memory pressure, swap, compressed memory, counters and top processes, run `sample` and
read `status`:

```sh
slimemold resources sample --json
slimemold resources status --json | python3 -m json.tool
```

```json
{
  "schema_version": 1,
  "latest": {
    "boot": "00000000-0000-0000-0000-000000000000",
    "at": 1798749100,
    "pressure": "normal",
    "counters": {
      "process_slots": { "observed": 312, "ceiling": 16000 },
      "file_entries": { "observed": 4210, "ceiling": 491520 }
    },
    "issues": ["process_inventory_partial", "disk_available_unknown", "launch_records_unavailable"],
    "compressed_bytes": 512000000,
    "swap_used_bytes": 128000000,
    "processes": [
      { "pid": 4201, "name": "example-app", "cpu_ns": 1200000000, "rss_bytes": 268435456, "current_owner": null }
    ],
    "disk": { "path": "/", "free_bytes": 442918502400, "available_known": false, "max_builds_to_start": 2, "…": "…" }
  },
  "findings": [],
  "active_finding_count": 0
}
```

(The JSON above is shortened and uses placeholder values; with a pipe, check exit codes without
`| python3 -m json.tool`.) `resources sample` is silent on success without `--json`. On a real
installation the clock service runs it every 60 seconds via `[jobs.resources]` (see
[Schedules and the clock](schedules-and-the-clock.md)). Use `resources history --limit 30 --state-dir ...`
to read earlier minute samples.

## 4. One check for all repositories

`slimemold standards` runs one executable you choose, stores its JSON output in `standards.json` in
the clock state directory, and prints one table across all repositories. Slime Mold knows no
standard or project by name.

Make two sample repositories and a small standalone Python script in a dedicated trial folder
(`~/first-fleet/standards-trial`) so nothing collides with real repositories:

```sh
mkdir -p ~/first-fleet/standards-trial/repos/widget ~/first-fleet/standards-trial/repos/sprocket
printf "# Widget\n" > ~/first-fleet/standards-trial/repos/widget/README.md
cat > ~/first-fleet/standards-trial/check-standards.py <<PY
#!/usr/bin/env python3
import json
from pathlib import Path

repos = Path("$HOME/first-fleet/standards-trial/repos")
projects = []
for name in sorted(p.name for p in repos.iterdir() if p.is_dir()):
    has_readme = (repos / name / "README.md").is_file()
    projects.append({
        "name": name,
        "repo": f"acme/{name}",
        "owner": "team-example",
        "kinds": ["all"],
        "results": {
            "readme": {
                "follows": has_readme,
                **({} if has_readme else {"detail": "missing README.md"}),
            }
        },
    })

print(json.dumps({
    "schema_version": 1,
    "standards": [
        {"id": "readme", "title": "README", "kinds": ["all"], "description": "Repository has README.md.", "judged": False},
        {"id": "docs", "title": "Docs", "kinds": ["all"], "description": "Docs match current behaviour.", "judged": True},
    ],
    "projects": projects,
    "problems": [],
}))
PY
chmod 755 ~/first-fleet/standards-trial/check-standards.py
```

Create `~/.config/slimemold/standards.toml` (`command[0]` must be an absolute path without `..`;
replace `/Users/you` with your home directory path from `echo "$HOME"`):

```toml
command = ["/usr/bin/python3", "/Users/you/first-fleet/standards-trial/check-standards.py"]
stale_after_days = 8
timeout_seconds = 30
```

Run the check and show the table:

```sh
slimemold standards check
slimemold standards
```

```text
Checked 2 projects against 2 standards.
Checked: 2026-12-31 20:31 UTC  Stale after: 8d

PROJECT   readme   docs
sprocket  differs  unchecked
widget    follows  unchecked

Details:
  sprocket / readme: missing README.md
```

For standards marked `"judged": true`, you or an agent record the result with `standards record`:

```sh
slimemold standards record --project widget --standard docs --status differs --detail "quickstart outdated"
```

```text
Recorded differs for widget / docs.
```

The clock does **not** run `standards check` on its own; run it by hand or from your own schedule.
Add `--json` to `slimemold standards` for the machine-readable document.

## Undo

Remove only the files and folders you created for this page. Do **not** delete directories or
configs you had before; if you backed up an existing `cleanup.toml`, `resources.toml` or
`standards.toml`, restore the backup instead of deleting it.

```sh
rm -rf ~/first-fleet/standards-trial /path/to/trial
```

Delete only the config files you created for this page (leave out any file you had before):

```sh
rm -f ~/.config/slimemold/cleanup.toml ~/.config/slimemold/resources.toml ~/.config/slimemold/standards.toml
```

If you created a separate `--state-dir` only for this page, remove its `cleanup/`, `resources/`,
`history.sqlite3` (plus any `-wal` or `-shm` files beside it), `standards.json`,
`standards-check.lock` and `standards-store.lock`. Leave your real clock state directory alone if
you use it for anything else.

---

## In full

Complete reference facts from the implementation. For all guides and reference pages, see
[All guides](README.md).

### Cleanup in full

`cleanup.toml` keys (max 64 KiB; unknown keys are refused):

| Key | Default | Meaning |
| --- | --- | --- |
| `mode` | `"dry_run"` | `"dry_run"` only lists; `"apply"` allows deletion (with `--apply` or the clock's daily start) |
| `at` | unset | Daily local time (`HH:MM`) when the clock starts cleanup after an applied service poll |
| `zone` | `"UTC"` | IANA time zone for `at` |
| `work_roots` | `[]` | Folders searched (depth 4) for linked worktrees; requires `clone_roots` |
| `clone_roots` | `[]` | Folders holding clones those worktrees belong to; nothing in them is deleted except a removed worktree's `.git/worktrees/<name>` entry |
| `scratch_roots` | `[]` | Folders searched (depth 6) for Cargo `target/` and pytest `pytest-<number>` / `garbage-*` folders inside `pytest-of-*` |
| `worktree_min_age_hours` | `24` | Integer `1`–`8760`; idle time required before removing a worktree |
| `scratch_min_age_hours` | `48` | Integer `1`–`8760`; idle and arrival time required before removing scratch output |
| `[[exact_targets]]` | `[]` | Up to `1000` single folders with exact keys `path`, `dev`, `ino`, `kind` (`"cargo_target"` or `"quarantine"`); age is ignored. A `quarantine` folder requires a `.source.jsonl` inventory whose first line is `{"source": "..."}` followed by one JSON string per top-level entry matching the directory exactly, with no symlinks |

**Placement rules:** absolute paths only (no `~`, no `..`, no `/`). Roots inside one key may not
overlap, `work_roots` / `scratch_roots` / `exact_targets` may not overlap `clone_roots`,
`work_roots` may not overlap `scratch_roots`, none of those may contain the home directory, an
exact target may not *contain* a configured `work_root` or `scratch_root` (an exact target inside
one is accepted and deduplicated in favor of `exact_target`), and `scratch_roots` may not be or
contain a shared temporary directory (`/tmp`, `/private/tmp`, `/var/tmp`, `/private/var/tmp`, or
the OS temp directory). Symlinks along the way to a root and roots owned by another user are
refused.

**Scratch arrival check:** for `scratch_roots`, parent folders up to the root must not have been
moved, added to or removed from within `scratch_min_age_hours`; for `pytest-of-*`, only a move
counts, until the next test run.

**Recognized build output inside worktrees:**

- `target/` (Cargo): `CACHEDIR.TAG` signature plus only Cargo's own top-level files/directories.
- `.build/` (Swift): `workspace-state.json` or `CACHEDIR.TAG`, plus only SwiftPM top-level entries.
- `.venv/`: `pyvenv.cfg` plus only standard virtualenv top-level entries.
- `node_modules/`: package-manager marker in this folder or a parent workspace `node_modules/`, plus
  only known top-level files (directories and links allowed inside).
- `__pycache__/`: only `.pyc` / `.pyc.<digits>` files.
- `.pytest_cache/`, `.mypy_cache/`, `.ruff_cache/`: `CACHEDIR.TAG` plus only tool cache entries.
- `.coverage` and `.coverage.*`: regular SQLite file with exactly coverage.py's seven tables and
  autoindexes.

**Worktree checks:** must be a linked worktree registered in `git worktree list`, owned by you, on
one filesystem, unlocked, not on the repository's default branch (`default_branch`), with no
submodules, nested Git repository, worktree-local refs (`worktree_refs`), merge/rebase/operation in
progress, staged/modified/untracked files, or `filter.*` config (`custom_filter`), a valid reflog
with no unreachable authored commits (branch reflogs included), idle for at least
`worktree_min_age_hours`, and on GitHub (via `GH_TOKEN_<OWNER>` or `GH_TOKEN`) a merged or closed
PR from the same repository and branch with the exact head commit (or, for detached HEAD, a commit
on the default branch produced by a merged PR) and no open PR.

**In-use checks and atomic removal:** nothing is deleted while open in `lsof`, in a live
Hooklinesinker session's working directory (or parent folder for build output), named in an open
dispatch attempt, linked on `PATH`, or at an `unsupported_path`. A failed start or a pending
retirement keeps the attempt open. Once retirement records a verified exit for that launch,
the attempt stops protecting the folder. If any check cannot run, including when exit records
conflict, the run records `in_use_unknown` and deletes nothing. Before deletion, the folder is
re-checked, renamed into a sibling `.slimemold-cleanup-*` directory, checked again together with
Git's records, and put back if anything changed. Just before the first unlink, the run writes a
marker beside the folder so a later run can finish an interrupted deletion (`interrupted_removal`).
A folder cut off earlier stays as `interrupted_cleanup` for you to inspect or restore. A run stops
deleting after 4 hours. Concurrent runs print `busy` and exit `0`.

**Scheduled run and records:** the clock launches `cleanup run --as-clock --scheduled` detached
after the first applied service poll at or after `at`, passing the clock's base environment plus
only `GH_TOKEN` / `GH_TOKEN_*` from secrets. A missed day before midnight is caught up after
midnight only if the previous day ran. A paused clock stops before the next deletion. Every run
appends `cleanup-run` to `history.sqlite3` and writes a private JSON record under
`<state_dir>/cleanup/runs/` (pruned after 90 days by the clock service, not by `cleanup run`
itself). `cleanup report` reads those records, computes `deleted.by_kind`, and lists `growing`
kept folders across finished runs. A missing `cleanup.toml` prints `unconfigured` and exits `0`;
`cleanup run` exits `1` on errors (including unreadable config); `cleanup report` accepts `--days`
from `1` to `90`.

**Records and space note:** `allocated_bytes` counts the blocks each file occupies. Files that
share blocks with a copy elsewhere free less than that, so compare `disk_before` with `disk_after`.

**Rollback note:** older builds ignore `cleanup.toml` and `cleanup/`, but refuse a definitions
commit or manifest containing `rules/cleanup.toml`. See
[Updating and rolling back](updating-and-rolling-back.md#4-before-going-back-over-several-versions).

See [Commands](commands.md#cleanup) and
[Configuration files](configuration-files.md#cleanuptoml).

### Machine resources and disk space in full

**CLI commands:**

- `slimemold resources disk [--check-start | --check-running] [--running N] [--slot N] [--config FILE] [--json]`
- `slimemold resources sample [--config FILE] [--state-dir DIR] [--json]`
- `slimemold resources status [--finding ID] [--state-dir DIR] [--json]`
- `slimemold resources history [--limit N] [--since UNIX] [--pid PID] [--state-dir DIR] [--json]`
- `slimemold resources inspect --boot UUID --pid PID --started-us USEC [--json]` (not run here)
- `slimemold resources register-exclusive --boot UUID --pid PID --started-us USEC [--json]` (supervisor only; not run here)
- `slimemold resources follow FINDING [--disposition exclusive|adopted|excluded|unresolved] [--evidence REF] [--json]` (monitor session only; not run here)
- `slimemold resources adopt FINDING [--json]` (bound session only; not run here)
- `slimemold resources defer FINDING --until UNIX [--json]` (monitor session only; not run here)

`resources.toml` (max 4,096 bytes; unknown keys are refused) requires `monitor` (a configured agent
name on the recipient list and administrator policy) and accepts an optional `[disk]` table:

| Key | Default | Rule |
| --- | --- | --- |
| `disk.path` | `"/"` | Absolute path without `..` on the volume to probe |
| `disk.available_warning_gib` | unset | Positive GiB number (up to `2^33`); warning after `window_seconds` |
| `disk.free_floor_gib` | unset | Positive GiB number at or below `available_warning_gib` and `build_tiers[0].stop_free_gib`; critical on first reading |
| `disk.window_seconds` | `300` | Integer `1`–`86400` |
| `disk.build_tiers` | unset | Non-empty list of tables, each with `start_free_gib`, `stop_free_gib`, `start_available_gib`, `stop_available_gib`; start >= stop, non-decreasing across tiers |

**Disk figures:** `free_bytes` comes from `statvfs`; `available_bytes` adds macOS purgeable space
(`available_source = "macos_important"`, or `"statvfs"` when equal to `free_bytes`) when available,
so it already includes `free_bytes` — never add them. When macOS refuses the second figure,
`available_known` is `false`, `available_bytes` repeats `free_bytes`, and `issues` includes
`disk_available_unknown`.

**Build gate exit codes:** `0` start / keep running; `75` wait / stop (highest `--slot` yields
first, `--slot 1` stops below tier 1 stop limits); `1` (or any other code) reading/config failed,
`build_tiers` unset, or `available_bytes` unknown when it matters (wait before starting; keep
running if already active).

**Sustained findings:** 80% of a core for 10 minutes (CPU), warning memory pressure for 5 minutes or
2 critical readings (memory), 80% of a known process/file counter limit for 5 minutes (counter),
free space below `free_floor_gib` on the first reading or available space below
`available_warning_gib` for `window_seconds` (disk; two healthy readings resolve; critical wakes at
most once an hour, except one early severe-drop wake when free space falls below half of
`free_floor_gib`, which then cools severe wakes for an hour; an open disk finding closes as
`unknown` after 15 minutes of failed readings or missing available space). Under `warning` or `critical` memory pressure on macOS, the sampler also
runs `/usr/bin/top -l 1 -o mem -n 10 -stats pid,command,mem,cmprs` (4-second timeout) to capture
`memory_processes` (PID, name, footprint, compressed memory only; omitted from monitor wakes).

**Readings and stop authority:** samples live in `<state_dir>/resources/readings.sqlite3` (20-second
deadline on `sample`; overlapping calls print `{"status": "busy"}` with `--json` and are silent
otherwise). A listed local PID that has already exited (`ESRCH`) at lookup does not make the local
inventory partial (`local_inventory_partial`); other lookup errors, sampling timeouts, and PIDs now
belonging to another user still do. A `live` or `finish_requested` dispatch attempt whose recorded
process lifetimes are all gone is settled for the ownership reading (no owner and no
`dispatch_live_unverified`), while partial survival remains an issue. If `/usr/bin/top` fails or
times out during a memory-pressure reading, the reading is still stored and
`memory_processes_unavailable` is added to `issues`. A pending result with `case_busy` on `adopt`,
`defer`, or `follow` gives a retry time; retry then to persist the operation. An applied service
nudge wakes `monitor` for findings and missing readings. Stopping an
eligible exclusive workload of an ended session requires a root-owned, root-only-writable
`/etc/slimemold/resource-cleanup.toml` naming the same `monitor`, 20 continuous minutes over
threshold (including 10 minutes of verified absence), and `--disposition exclusive --evidence REF`
(`run:<32 lowercase hex>` or `dispatch:<32 lowercase hex>`).

**Disk probe errors:** a failed `statvfs` or macOS important-available probe adds `disk_unavailable`
to `issues` (each of the two figures has 2 seconds to answer). An invalid `resources.toml` adds
`disk_policy_unavailable` and skips the disk figures while keeping the rest of the reading. In
`slimemold resources disk --json`, `valid` is `false` and `reason` is `disk_unavailable` or
`disk_policy_unavailable`.

**Rollback note:** older builds still read `readings.sqlite3` (new fields are additive), but refuse
a `resources.toml` containing `[disk]`. Unload any separate 60-second `resources sample` job before
reverting to a build without `resources sample`. See
[Updating and rolling back](updating-and-rolling-back.md#4-before-going-back-over-several-versions).

See [Commands](commands.md#resources) and
[Configuration files](configuration-files.md#resourcestoml).

### Project standards in full

`standards.toml` (max 64 KiB; unknown keys refused):

| Key | Default | Rule |
| --- | --- | --- |
| `command` | required | Non-empty list of printable strings; `command[0]` absolute path without `..` |
| `stale_after_days` | `8` | Integer `1`–`3650`; marks older results with `*` in the table |
| `timeout_seconds` | `120` | Integer `1`–`1800` |

**Check command output contract:** prints one UTF-8 JSON object (max 4 MiB, no NaN/Infinity,
closed stdin, stderr discarded, inherits caller environment, exits `0`) with exact top-level keys:
`schema_version` (`1`), `standards` (up to `500`, each `{id, title, kinds, description, judged}`),
`projects` (up to `1000`, each `{name, repo, owner, kinds, results}` plus optional `exceptions`),
and `problems` (up to `500` strings). `"all"` is added to a project's `kinds` automatically.
Automated results (`judged: false`) contain `{follows: bool}` plus optional `detail`; judged
standards must **not** appear in `results`. Exceptions map standard ID to reason and override
`differs` (never `follows`, `not_applicable`, or `unchecked`).

**Merge and locking:** `standards check` holds `standards-check.lock` (a concurrent run fails
immediately without touching state) and merges under `standards-store.lock` into
`<state_dir>/standards.json` (max 16 MiB). A failed, timed-out or invalid command changes no stored
result and saves `run_problem`. A partial run (non-empty `problems`) preserves prior results,
judgements and exceptions for omitted standards/projects; a complete run drops unlisted ones.
`standards record` takes only `standards-store.lock` (waits up to 5 seconds) so it works while a
check runs; it accepts only `follows` or `differs` for existing judged standards that apply to the
project.

**Result statuses:** `follows`, `differs`, `exception`, `not_applicable` (`n/a` in the table),
`unchecked`. Results older than `stale_after_days` show `*` and carry `stale: true` in JSON.
Each project and the top-level document also include `totals` (`differs`, `follows`, `exception`,
`not_applicable`, `unchecked`, `old`, `problems`, plus `complete`, `affected_projects`, and
`total_projects` at top level; top-level `totals` is `null` when unconfigured, unreadable, or when
no standards or projects are stored yet). Totals
cover everything without filtering by kind; a client that filters by kind counts for itself.

**Rollback note:** older builds ignore `standards.json` and the two lock files, but refuse a
definitions commit or manifest containing `rules/standards.toml`. See
[Updating and rolling back](updating-and-rolling-back.md#4-before-going-back-over-several-versions).

See [Commands](commands.md#standards) and
[Configuration files](configuration-files.md#standardstoml).
