# Installer internals (`src/slimemold/install/`)

This page is for contributors working on `src/slimemold/install/` and authors of site wrappers around the standalone installer. For installing, updating, rolling back and recovering Slime Mold, see [Updating and rolling back](user/updating-and-rolling-back.md) and [`slimemold self`](user/commands.md#self).

The installer is a single self-contained, standard-library-only package (`src/slimemold/install/`) with no imports from the rest of Slime Mold and nothing expanded by `git archive`.

It runs in three identical ways:

1. **Unpacked standalone folder (separately pinnable by git tree hash, no outer files or installed `slimemold` required):**
   `python3 -I -B /path/to/install [FIXED_OPTIONS] <command> [-- CALLER_OPERANDS...]`
2. **Directly from an unpacked release source archive or checkout (first-time bootstrap):**
   `python3 -I -B slimemold-X.Y.Z/src/slimemold/install --prefix /example/prefix install -- X.Y.Z`
3. **From an installed Slime Mold build:**
   `slimemold self [FIXED_OPTIONS] <command> [-- CALLER_OPERANDS...]` (or `<versions-dir>/previous/bin/slimemold self ...` when `current` is damaged).

Pass `-B` when invoking a pinned read-only installer directory so Python does not write `__pycache__` files into it. Accounts, privileges, ownership, configured sources, wrappers, and service restarts remain outside this tool.

## Site-wrapper calling form

Fixed site options appear **before** the command and `--`; caller operands (`--keep=<version>` and, for `install`/`restore`/`activate`, one target) appear after `--` and can never override fixed options. No abbreviated options are accepted anywhere. See [Updating and rolling back](user/updating-and-rolling-back.md#fixed-options-caller-operands-and-actions) for the full option list.

When sharing a layout with an earlier installer, pass `--complete-marker` explicitly with that site's marker name. A site wrapper can pin `src/slimemold/install/` by its git tree hash, unpack it into a protected directory, and invoke it directly:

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

Update a protected standalone folder by advancing the pinned git tree hash of `src/slimemold/install/` and unpacking it there. Because it does not run from `current`, `status`, `activate`, and `rollback` always work offline even if `current` is missing or broken.

## Verification internals (`install` and `restore`)

- **Exact release (`X.Y.Z`):** fetches release metadata over verified HTTPS using compiled-in system TLS trust roots (ignoring inherited proxies and `SSL_CERT_FILE`/`SSL_CERT_DIR`), cross-checks `SHA256SUMS` when published, downloads both `slimemold-X.Y.Z-py3-none-any.whl` and `slimemold-X.Y.Z.tar.gz`, verifies their SHA-256 digests, checks `pyproject.toml` name, version, and zero runtime dependencies inside the sdist, and installs the wheel offline via the new virtualenv's `python -I -m pip --isolated install --no-deps --no-index`.
- **Commit on `main`:** fetches only `refs/heads/main` (`--no-tags`) into `<versions-dir>/.src.git`, refuses a fetched commit not on `origin/main`, exports with `git archive` (so `.gitattributes` `export-subst` expands the commit ID into `runtime/_build.py`), builds a wheel in a temporary virtualenv from the hash-pinned `build-requirements.txt` (`--require-hashes --only-binary=:all: --no-deps`, then `pip wheel --no-deps --no-build-isolation --no-index`), verifies zero runtime dependencies, and installs into `main-<12-char sha>` using the new virtualenv's `pip`.
- **Static verification (both paths):** runs without executing the target interpreter or importing the installed program. Checks the executable `bin/slimemold` command, installed `slimemold` distribution metadata (`Name`, `Version`, `slimemold = slimemold.cli:main` entry point, and `slimemold/cli.py`), and that no unexpected expanded archive revision is present (for `main` commits, `ARCHIVED` in `slimemold/runtime/_build.py`, or legacy `slimemold/_build.py`, must match the full expected commit ID, matching the [health contract](health-contract.md); legacy plain releases without `_build.py` remain supported). Writes the completion marker last before switching `current`.
- **Idempotency:** for a `main` commit, skipping the fetch requires the full 40-character ID to match the installed archive revision, relying on the ancestry check at installation time rather than checking current `main` again. Short IDs, refs and omitted targets still fetch.

## Locking and failure-safety invariants

For retention, environment isolation, and exit codes (`0`, `1`, `2`, `130`), see [Updating and rolling back](user/updating-and-rolling-back.md#retention-locking-environment-and-exit-codes).

- **Locking:** uses an atomic `mkdir` lock at `<versions-dir>/.lock`, compatible with external `mkdir`-based tools. Never steals or removes an existing `.lock`; refuses with a diagnostic naming the exact path.
- **Pre-switch checks:** source verification and wheel builds finish before an abandoned partial target directory is replaced, and installation plus static verification finish before the completion marker is written or `current` is switched. Protected incomplete directories (`current`, `previous`, `--keep`, or active in `deploy.log` within 48 hours) are never deleted. Non-symlink occupants of `current`, `previous`, or `bin/slimemold` and non-canonical `current`/`previous` targets (anything other than a bare version name or `main-<12-char sha>`) are refused before any switch begins; read-only `status` and offline `restore` of missing versions remain usable with absent or dangling canonical links.
- **Signals and crash recovery:** `SIGINT`, `SIGTERM`, and `SIGHUP` are deferred across the `current`, `previous`, and `deploy.log` update, while pruning remains interruptible. Pre-switch errors and signals clean up partial version directories, `.work.*` directories, and `.lock`. After an abrupt `SIGKILL`, remove `.lock` manually once no writer runs; the next `install` or `restore` cleans up `.work.*` and rebuilds unprotected incomplete targets.
- **Isolated environment:** sets `umask 022` and reads only `SUDO_USER` from the caller's environment (for `deploy.log`). Building with `slimemold self ... install` always creates the new virtualenv from the base Python interpreter, never chaining onto an older Slime Mold virtualenv.

## Limitations

- **Site setup stays outside:** service accounts, permissions, sudo rules, discovering in-use version pins from running processes, and reloading services remain the caller's or site's job.
- **Build configuration on `main`:** pinning `src/slimemold/install/` protects the installer code itself, not the build configuration inside a `main` commit being built.
- **Zero runtime dependencies:** the installer enforces `dependencies = []` and refuses packages that declare runtime dependencies.
- **Offline `--main` builds:** building a commit from `main` needs PyPI access for the hash-pinned `hatchling` wheels unless `--build-find-links` points at a local wheelhouse.
- **Refreshing `build-requirements.txt`:** updating the pinned `hatchling` versions and SHA-256 hashes in `src/slimemold/install/build-requirements.txt` is manual.
