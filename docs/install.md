# Installing, updating, and rolling back Slime Mold

Slime Mold includes its own version installer and offline recovery tool in a single self-contained,
standard-library-only folder (`src/slimemold/install/`) with no imports from the rest of Slime Mold
and nothing expanded by `git archive`.

It runs in three identical ways:

1. **Unpacked standalone folder (separately pinnable by git tree hash, no outer files or installed `slimemold` required):**
   `python3 -I -B /path/to/install [FIXED_OPTIONS] <command> [-- CALLER_OPERANDS...]`
2. **Directly from an unpacked trusted release source archive or checkout (first-time bootstrap):**
   `python3 -I -B slimemold-X.Y.Z/src/slimemold/install --prefix /example/prefix install -- X.Y.Z`
3. **From an installed Slime Mold build:**
   `slimemold self [FIXED_OPTIONS] <command> [-- CALLER_OPERANDS...]` (or `<versions-dir>/previous/bin/slimemold self ...` when `current` is damaged).

Pass `-B` when invoking a pinned read-only installer directory so Python does not write `__pycache__`
files into it. Accounts, privileges, ownership, configured sources, wrappers, and service restarts
remain outside this tool and belong to your machine setup.

## Prerequisites

- **Python 3.13 or newer** with `venv` and `ensurepip` (isolated `python -I -m venv` and `pip --isolated`).
- **For exact releases:** HTTPS access to GitHub releases (or a local mirror via `--github-url` / `--github-api-url`). Slime Mold has zero runtime dependencies.
- **For commits on `main`:** `git` in `/usr/bin:/bin:/usr/sbin:/sbin` (or an explicit `--git PATH`). A new build also needs HTTPS access to the repository and PyPI for the hash-pinned `hatchling` build backend (or a local wheelhouse via `--build-find-links`). A complete installed version with a matching full 40-character commit can be reused offline.

## First-time bootstrap

Download and verify a release source archive (`slimemold-X.Y.Z.tar.gz`) against the release's
`SHA256SUMS` (or unpack a trusted checkout), then invoke `src/slimemold/install` directly with
`python3 -I -B`:

```sh
tar -xzf slimemold-VERSION.tar.gz
python3 -I -B slimemold-VERSION/src/slimemold/install \
  --prefix /example/prefix \
  install -- VERSION
```

Running `python3 -I -B` on the installer directory loads only `src/slimemold/install/` and never
imports any installed `slimemold` package. It creates `/example/prefix/tools/slimemold/VERSION`,
statically verifies the installed executable and package metadata (without starting or importing the
installed program), writes the completion marker last, links `current` and
`/example/prefix/bin/slimemold`, and appends one line to `deploy.log`.

Add `/example/prefix/bin` to `PATH`, or invoke `/example/prefix/bin/slimemold` directly.

## Layout and command symlink takeover

When given `--versions-dir V` and `--bin-dir B` (or `--prefix P`, which sets
`V = P/tools/slimemold` and `B = P/bin`), the installer writes only inside `V` and `B`:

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
    .slimemold-install-complete  # default completion marker (override with --complete-marker)
```

- **Command symlink takeover:** if `<bin-dir>/slimemold` is already a symlink (for example from a
  previous installer or layout), `install`, `activate`, and `rollback` atomically replace it so it
  points to `<versions-dir>/current/bin/slimemold`. If `<bin-dir>/slimemold` is a regular file or
  directory instead of a symlink, the command refuses before switching `current`.
- Unrelated files or directories inside `<versions-dir>` and sibling tools outside it are left alone.
- Every switch atomically replaces `current` (and `previous`), appends one UTC line
  (`<ISO-8601Z> <SUDO_USER-or-user> slimemold <old-or-none> -> <new>`) to `deploy.log`, and prunes old builds.

## Fixed options vs caller operands (`--`)

Fixed site options appear **before** the command and before `--`. No abbreviated options are
accepted anywhere. Everything after `--` is parsed by a strict caller-operand parser that accepts
only `--keep=<version>` and (for `install`, `restore`, `activate`) a single version or commit
operand — caller arguments after `--` can never override any fixed option.

### Fixed options

- Location (required; mutually exclusive):
  - `--versions-dir PATH` and `--bin-dir PATH` (separate fixed folders, e.g. for a site wrapper), or
  - `--prefix PATH` (shorthand for `--versions-dir PATH/tools/slimemold --bin-dir PATH/bin`).
- `--python PATH` — Python 3.13+ interpreter used to create version virtualenvs (refuses interpreters inside `--versions-dir`).
- `--build-requirements PATH` — hash-pinned build requirements file for commits on `main` (default: `build-requirements.txt` inside `src/slimemold/install/`).
- `--complete-marker NAME` — completion marker filename inside each version folder (default: `.slimemold-install-complete`; pass an existing site's marker name explicitly when sharing a layout with an earlier installer).
- `--repo OWNER/REPO` — GitHub repository slug (defaults to `pyproject.toml` or package metadata when present; pass explicitly when running `src/slimemold/install/` unpacked alone).
- `--github-url URL`, `--github-api-url URL`, `--git-url URL` — source overrides (`https://` or local `file://`/path).
- `--build-find-links DIR` — local wheelhouse for offline main-commit builds (`--no-index --find-links DIR`).
- `--git PATH` — explicit git binary (default: `git` from `/usr/bin:/bin:/usr/sbin:/sbin` only).

### Site-wrapper calling form

A site wrapper can pin `src/slimemold/install/` by its git tree hash, unpack it into a protected
directory, and pass fixed site options before `--` with only the caller's target and `--keep=` pins
after `--`:

```sh
python3 -I -B /example/pinned/install \
  --versions-dir /example/tools/slimemold \
  --bin-dir /example/bin \
  --python /example/python3 \
  --build-requirements /example/pinned/install/build-requirements.txt \
  --complete-marker .slimemold-install-complete \
  --repo owner/slimemold \
  install -- VERSION --keep=OLDER_VERSION
```

## Commands

### `install [--main] [-- [VERSION_OR_COMMIT] [--keep=VERSION ...]]`

- **Exact release (`X.Y.Z`):** canonical `MAJOR.MINOR.PATCH` only. Fetches release metadata over
  verified HTTPS using system trust roots (no inherited proxy or `SSL_CERT_FILE`/`SSL_CERT_DIR`),
  cross-checks `SHA256SUMS` when published, downloads both `slimemold-X.Y.Z-py3-none-any.whl` and
  `slimemold-X.Y.Z.tar.gz`, verifies their SHA-256 digests, verifies `pyproject.toml` name,
  version, and zero runtime dependencies inside the sdist, installs the wheel offline into an
  isolated virtualenv (running the new virtualenv's `python -I -m pip --isolated install --no-deps --no-index`),
  then verifies the install statically — without running the target interpreter or starting or
  importing the installed program — checking the executable `bin/slimemold` command, installed
  `slimemold` distribution metadata (`Name`, `Version`, `slimemold = slimemold.cli:main` entry
  point, and `slimemold/cli.py`), and that no unexpected expanded archive revision is present
  (legacy plain releases without `_build.py` remain supported), before writing the completion marker
  last and switching `current`.
- **Commit on `main` (omitted target, a commit/ref, or `--main` before `--`):** fetches only
  `refs/heads/main` (`--no-tags`) into `<versions-dir>/.src.git`, refuses a fetched commit not on
  `origin/main`, exports with `git archive` (so `.gitattributes` `export-subst` expands the commit
  ID into `runtime/_build.py`), builds a wheel in a temporary virtualenv using the hash-pinned
  `build-requirements.txt` (`--require-hashes --only-binary=:all: --no-deps`, then
  `pip wheel --no-deps --no-build-isolation --no-index`), verifies zero runtime dependencies,
  installs into `main-<12-char sha>` using the new virtualenv's `pip`, then verifies the install
  statically — without running the target interpreter or starting or importing the installed
  program — checking the executable `bin/slimemold` command, installed `slimemold` distribution
  metadata (plain package `Version`, `slimemold = slimemold.cli:main` entry point, and
  `slimemold/cli.py`), and that `ARCHIVED` in `slimemold/runtime/_build.py` (or legacy
  `slimemold/_build.py`) matches the full expected commit ID (matching the
  [health contract](health-contract.md)), writes the completion marker last, and switches `current`.
- **Idempotent:** if the target version already exists with its completion marker and executable,
  reuses it without downloading or rebuilding (and ensures `<bin-dir>/slimemold` points through
  `current`). For a `main` commit, skipping the fetch also requires the full 40-character ID to
  match the installed archive revision; this relies on the ancestry check at installation time,
  rather than checking current `main` again. Short IDs, refs and omitted targets still fetch.

### `restore [--main] [-- <VERSION_OR_COMMIT>]`

Materializes a release or verified commit on `main` with full verification and completion marker,
without changing `current`, `previous`, `bin/slimemold`, or `deploy.log`, and without pruning.

### `activate [-- <INSTALLED_VERSION> [--keep=VERSION ...]]`

Offline switch to an already-installed complete version (`X.Y.Z`, `X.Y.Z-pre`, or `main-<12hex>`).
Refuses missing or incomplete versions without touching `current`.

### `rollback [-- [--keep=VERSION ...]]`

Offline switch back to the recorded `previous` version (if complete).

### `status [--json]`

Read-only; creates no directories. Prints `slimemold: <current> (rollback to <previous>)` or
`slimemold: not deployed`, or a versioned JSON object with `--json`.

### Pins and retention

Pass repeatable `--keep=<version>` pins for versions that running sessions still use. Pruning
after a switch retains:

- `current` and `previous`,
- every explicitly pinned `--keep=<version>`,
- every version active in `deploy.log` within the last 48 hours,
- the newest complete builds up to 3 total non-pinned/non-recent builds (including `current` and
  `previous`),
- `.src.git`, dotfiles, unrelated files/directories, and sibling tools.

Incomplete version directories (lacking the completion marker) are pruned on the next switch.
Before deleting any version directory during pruning, its completion marker is unlinked first so an
interrupted deletion can never leave a half-deleted directory eligible for activation.

## Environment, locking, and exit codes

- **Isolated environment:** sets `umask 022`, `PATH=/usr/bin:/bin:/usr/sbin:/sbin`,
  `HOME=<versions-dir>/.home`, `XDG_CACHE_HOME=<versions-dir>/.cache`, ignores user and system
  `git`/`pip` configs, disables environment proxies (`HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`),
  uses compiled-in OpenSSL trust roots (ignoring `SSL_CERT_FILE`/`SSL_CERT_DIR`), and takes no
  settings from the caller's environment (only `SUDO_USER` for the `deploy.log` user column). Runs
  with `python3 -I -B` from any working directory.
- **Locking:** uses an atomic `mkdir` lock at `<versions-dir>/.lock`, compatible with external
  `mkdir`-based tools. Never steals or removes an existing `.lock`; if `.lock` is present, refuses
  with a diagnostic naming the exact `.lock` path so a live writer is never clobbered.
- **Interruption and failure safety:** source verification and wheel builds finish before an
  abandoned partial target directory is replaced, and wheel installation plus static identity
  verification finish (without executing or importing the installed program) before the completion
  marker is written or `current` is switched. Existing version directories lacking the completion marker are never
  deleted if still protected (`current`, `previous`, `--keep`, or active in `deploy.log` within
  48 hours): `install` and `restore` refuse and explain how to recover once unused. Non-symlink
  occupants of `current`, `previous`, or `bin/slimemold` (files or directories) and non-canonical
  `current`/`previous` symlink targets (anything other than a bare version name like `VERSION` or
  `main-<12-char sha>`) are refused before any switch or replacement begins; read-only `status`
  and offline `restore` of missing versions remain usable for absent or dangling canonical links.
  `SIGINT`, `SIGTERM`, and `SIGHUP` are deferred across the short `current`, `previous`, and
  `deploy.log` update so a switch never loses its predecessor or retention record, while pruning
  remains interruptible. On any pre-switch error or `SIGINT`/`SIGTERM`/`SIGHUP`, partial version
  directories, `.work.*` directories, and `.lock` are cleaned up while `current` stays active and
  usable. After an abrupt crash (`SIGKILL`), remove the diagnosed `.lock` once confirmed no writer
  is running; the next `install` or `restore` cleans up abandoned `.work.*` directories and
  rebuilds any unprotected incomplete target cleanly.
- **Exit codes:**
  - `0` — requested version is active (`install`/`activate`/`rollback`), materialized (`restore`), or printed (`status`).
  - `1` — operational, verification, lock, or filesystem error (`current` is unchanged; if an unexpected post-switch bookkeeping error occurs, stderr explicitly reports that `current` was switched).
  - `2` — invalid arguments, abbreviated option, disallowed option after `--`, or invalid version/ref/`--keep` value (`current` unchanged).
  - `130` — interrupted (`SIGINT`/`SIGTERM`/`SIGHUP`), partial state cleaned up (`current` unchanged; if interrupted after `current` was already switched, stderr explicitly identifies the active version).

## Updating the installer and recovering without a working `current`

- **Pinned standalone folder (recommended for protected sites):** update by advancing the pinned
  git tree hash of `src/slimemold/install/` and unpacking it to your protected installer folder.
  Invoke it with `python3 -I -B`. Because it does not run from `current`, `status`, `activate`, and
  `rollback` always work offline even if `current` is missing or broken.
- **Using an installed build:** running `<bin-dir>/slimemold self ... install` creates the new
  version from the base Python interpreter (never chaining the new virtualenv onto an older
  Slime Mold virtualenv), so pruning older versions later never breaks newer builds. If `current`
  is broken and `previous` includes `slimemold self`, recover offline with:
  ```sh
  /example/tools/slimemold/previous/bin/slimemold self \
    --versions-dir /example/tools/slimemold --bin-dir /example/bin rollback --
  ```
- **Without any working installed `slimemold`:** unpack a verified release sdist or trusted
  checkout and run `python3 -I -B slimemold-X.Y.Z/src/slimemold/install ... rollback --` (or `install -- X.Y.Z`).

## Limitations

- **Check startup after each switch.** Static verification can accept a correctly labelled build
  that fails to start. As the account that normally runs Slime Mold, run
  `<bin-dir>/slimemold --version` and check that it reports the expected version. If the command
  fails or reports another version, use the pinned installer with the same fixed options and
  `rollback --` to return to a working `previous` version. If there is no working predecessor,
  use the pinned installer to install a known good version. Check the version again after recovery.
- **Site setup stays outside:** service accounts, permissions, sudo rules, discovering in-use
  version pins from running processes, and reloading services remain the caller's or site's job.
- **Build configuration on `main`:** pinning `src/slimemold/install/` protects the installer code
  itself, not the build configuration inside a `main` commit being built.
- **Zero runtime dependencies:** the installer enforces `dependencies = []` and refuses packages
  that declare runtime dependencies.
- **Offline `--main` builds:** building a commit from `main` needs PyPI access for the hash-pinned
  `hatchling` wheels unless `--build-find-links` points at a local wheelhouse.
- **Refreshing `build-requirements.txt`:** updating the pinned `hatchling` versions and SHA-256
  hashes in `src/slimemold/install/build-requirements.txt` is manual.
