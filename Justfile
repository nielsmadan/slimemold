_env_workers := env("SLIMEMOLD_TEST_WORKERS", "")
workers := if _env_workers == "" { "6" } else { _env_workers }
_xdist_args := if workers == "0" {
    ""
} else if workers =~ '^(?:[1-9][0-9]*|auto|logical)$' {
    "-n " + workers + " --dist loadgroup"
} else {
    error("invalid workers value '" + workers + "': expected 0, a positive integer, auto, or logical")
}

[private]
default:
    @just --list

setup:
    @uv sync --locked --all-groups
    @lefthook install

test:
    @env -i PATH="$PATH" HOME="$HOME" TMPDIR="${TMPDIR:-/tmp}" uv run --locked pytest {{_xdist_args}} -q

test-sandbox:
    @env -i PATH="$PATH" HOME="$HOME" TMPDIR="${TMPDIR:-/tmp}" uv run --locked pytest {{_xdist_args}} -m "not host_capability" -q

test-host:
    @env -i PATH="$PATH" HOME="$HOME" TMPDIR="${TMPDIR:-/tmp}" uv run --locked pytest {{_xdist_args}} -m host_capability -q

coverage:
    @env -i PATH="$PATH" HOME="$HOME" TMPDIR="${TMPDIR:-/tmp}" uv run --locked pytest {{_xdist_args}} --cov --cov-report=term-missing -q

format:
    @uv run --locked ruff format
    @cd watchdog && cargo fmt

check-static:
    @uv run --locked ruff check
    @uv run --locked ruff format --check
    @uv run --locked mypy

check-python: check-static coverage

check: check-python check-watchdog

# Format check, clippy with warnings as errors, and tests for the deploy watchdog.
[working-directory: 'watchdog']
check-watchdog:
    @cargo fmt --check
    @cargo clippy --locked --all-targets -- -D warnings
    @cargo test --locked --quiet

build:
    @rm -rf dist build
    @uv build --sdist
    @uv build --wheel dist/slimemold-*.tar.gz

# Build the sdist and wheel, then install each into a fresh environment and smoke-test it.
check-dist: build
    #!/usr/bin/env bash
    set -euo pipefail
    version=$(uv version --short)
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    tar -tzf "dist/slimemold-${version}.tar.gz" | grep -qx "slimemold-${version}/uv.lock" || {
        echo "check-dist: the sdist carries no uv.lock" >&2
        exit 1
    }
    for archive in "dist/slimemold-${version}-py3-none-any.whl" "dist/slimemold-${version}.tar.gz"; do
        if [ ! -f "$archive" ]; then
            echo "check-dist: $archive was not built" >&2
            exit 1
        fi
        env_dir="$work/$(basename "$archive")-env"
        uv venv --quiet --python 3.13 "$env_dir"
        uv pip install --quiet --no-deps --python "$env_dir/bin/python" "$archive"
        reported=$(cd "$work" && "$env_dir/bin/slimemold" --version)
        if [ "$reported" != "slimemold $version" ]; then
            echo "check-dist: $archive reports '$reported', expected 'slimemold $version'" >&2
            exit 1
        fi
        (cd "$work" && "$env_dir/bin/slimemold" tick --help > /dev/null)
    done

# Cut a release with curtains: --dry-run, patch|minor|major or X.Y.Z, --yes.
[positional-arguments]
release *args:
    @LEFTHOOK=0 curtains "$@"
