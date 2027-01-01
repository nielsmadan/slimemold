import shutil
import sqlite3
import stat
from pathlib import Path

import pytest

from slimemold.spores import codex_worker_home, spore_checkout
from slimemold.spores.codex_worker_home import prepare_codex_home, verified_codex_home
from slimemold.spores.dispatch import Request, begin_attempt, record_request, transaction
from spores.test_attempt_checkout_cleanup import SandboxEnv, _prepare_checkout
from spores.test_attempt_checkout_cleanup import sandbox_env as sandbox_env  # noqa: PLC0414

type Start = tuple[Path, str, Path, Path]


@pytest.fixture
def start(sandbox_env: SandboxEnv) -> Start:
    state = sandbox_env.state
    receipt = record_request(state, Request("project", "task", "lead", "profile", "Brief"))
    attempt = begin_attempt(state, receipt).id
    shared = state.parent.resolve() / "shared"
    shared.mkdir()
    (shared / "config.toml").write_text("config")
    (shared / "skills").mkdir()
    return state, attempt, _prepare_checkout(sandbox_env, attempt), shared


def test_private_home_and_retry(start: Start) -> None:
    _, attempt, checkout, shared = start
    (shared / "sessions").mkdir()
    auth = shared.parent / "login"
    auth.mkdir()
    paths = prepare_codex_home(*start, auth_dir=auth)
    assert paths.home == checkout.with_name(f".{checkout.name}.codex")
    assert paths.sessions == shared / "sessions" / f"worker-{attempt}"
    assert paths.archived_sessions == shared / "archived_sessions" / f"worker-{attempt}"
    assert [
        stat.S_IMODE(path.stat().st_mode)
        for path in (paths.home, paths.sessions, paths.archived_sessions)
    ] == [
        0o700,
        0o700,
        0o700,
    ]
    assert {p.name: p.readlink() for p in paths.home.iterdir()} == {
        "config.toml": shared / "config.toml",
        "skills": shared / "skills",
        "sessions": paths.sessions,
        "archived_sessions": paths.archived_sessions,
        "auth.json": auth / "auth.json",
        "auth.lock": auth / "auth.lock",
    }
    (paths.home / "state.sqlite").touch()
    assert prepare_codex_home(*start, auth_dir=auth) == paths
    assert verified_codex_home(*start, auth_dir=auth) == paths


@pytest.mark.parametrize("kind", ["home", "leaf", "link", "parent", "writable"])
def test_refuse_untrusted_directories(start: Start, kind: str) -> None:
    state, attempt, checkout, shared = start
    parent = shared / "sessions"
    other = shared.parent / "other"
    other.mkdir(mode=0o700)
    if kind == "home":
        checkout.with_name(f".{checkout.name}.codex").mkdir(mode=0o700)
    elif kind == "leaf":
        (parent / f"worker-{attempt}").mkdir(mode=0o700, parents=True)
    elif kind == "link":
        shared = shared.parent / "alias"
        shared.symlink_to(other)
    elif kind == "parent":
        parent.symlink_to(other)
    else:
        shared.chmod(0o777)
    with pytest.raises(ValueError):
        prepare_codex_home(state, attempt, checkout, shared, auth_dir=None)
    assert list(other.iterdir()) == []


@pytest.mark.parametrize(
    "kind", ["home", "sessions", "archived_sessions", "mode", "target", "archive-link", "auth"]
)
def test_recheck_on_both_launch_and_retry(start: Start, kind: str) -> None:
    paths = prepare_codex_home(*start, auth_dir=None)
    assert {p.name for p in paths.home.iterdir()} == {
        "skills",
        "config.toml",
        "sessions",
        "archived_sessions",
    }
    if kind in {"home", "sessions", "archived_sessions"}:
        path = getattr(paths, kind)
        path.rename(path.with_suffix(".old"))
        path.mkdir(mode=0o700)
    elif kind == "mode":
        paths.sessions.chmod(0o755)
    elif kind in {"target", "archive-link"}:
        link = paths.home / ("sessions" if kind == "target" else "archived_sessions")
        link.unlink()
        link.symlink_to(paths.home)
    else:
        (paths.home / "auth.json").touch()
    for launch in (verified_codex_home, prepare_codex_home):
        with pytest.raises(ValueError):
            launch(*start, auth_dir=None)


def test_cleanup_respects_checkout_gates_and_preserves_sessions(
    start: Start, sandbox_env: SandboxEnv
) -> None:
    state, attempt, checkout, shared = start
    paths = prepare_codex_home(*start, auth_dir=None)
    dated = Path("2026/01/02")
    (paths.home / "sessions" / dated).mkdir(parents=True)
    (paths.home / "sessions" / dated / "history").write_text("saved")
    (paths.home / "archived_sessions" / "history").write_text("archived")
    spore_checkout.cleanup(state, attempt, sandbox_env.env, exited=lambda _: False)
    assert paths.home.is_dir()
    dirty = checkout / "extra"
    dirty.touch()
    spore_checkout.cleanup(state, attempt, sandbox_env.env)
    assert paths.home.is_dir()
    dirty.unlink()
    spore_checkout.cleanup(state, attempt, sandbox_env.env)
    assert not paths.home.exists()
    assert not checkout.exists()
    assert (shared / "sessions" / f"worker-{attempt}" / dated / "history").read_text() == "saved"
    assert (paths.archived_sessions / "history").read_text() == "archived"
    assert (shared / "config.toml").read_text() == "config"


def test_cleanup_keeps_replaced_home(start: Start, sandbox_env: SandboxEnv) -> None:
    state, attempt, checkout, _ = start
    paths = prepare_codex_home(*start, auth_dir=None)
    paths.home.rename(paths.home.with_suffix(".old"))
    paths.home.mkdir(mode=0o700)
    spore_checkout.cleanup(state, attempt, sandbox_env.env)
    assert paths.home.is_dir()
    assert checkout.is_dir()


def test_cleanup_resumes_if_home_was_removed_before_recording_it(
    start: Start, sandbox_env: SandboxEnv
) -> None:
    state, attempt, checkout, _ = start
    paths = prepare_codex_home(*start, auth_dir=None)
    transcript = paths.archived_sessions / "rollout.jsonl"
    transcript.write_text("retained")
    shutil.rmtree(paths.home)

    result = spore_checkout.cleanup(state, attempt, sandbox_env.env)

    assert result == {"path": str(checkout), "state": "removed"}
    assert transcript.read_text() == "retained"


def test_cleanup_keeps_archived_sessions_found_in_the_private_home(
    start: Start, sandbox_env: SandboxEnv
) -> None:
    state, attempt, checkout, _ = start
    paths = prepare_codex_home(*start, auth_dir=None)
    archive = paths.home / "archived_sessions"
    archive.unlink()
    archive.mkdir()
    transcript = archive / "rollout.jsonl"
    transcript.write_text("local history")
    result = spore_checkout.cleanup(state, attempt, sandbox_env.env)
    assert result is not None
    assert result["state"] == "retained"
    assert transcript.read_text() == "local history"
    assert checkout.is_dir()


def test_retry_after_checkout_removal_failure(
    start: Start, sandbox_env: SandboxEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, attempt, checkout, _ = start
    paths = prepare_codex_home(*start, auth_dir=None)

    def fail(item: spore_checkout.Checkout, parent: int) -> None:
        raise OSError

    with monkeypatch.context() as patch:
        patch.setattr(spore_checkout, "remove", fail)
        spore_checkout.cleanup(state, attempt, sandbox_env.env)
    assert not paths.home.exists()
    paths.home.mkdir(mode=0o700)
    spore_checkout.cleanup(state, attempt, sandbox_env.env)
    assert paths.home.is_dir()
    assert not checkout.exists()


def test_verify_does_not_create_directories(start: Start) -> None:
    _, _, _, shared = start
    with pytest.raises(ValueError):
        verified_codex_home(*start, auth_dir=None)
    assert not (shared / "sessions").exists()


def test_verify_does_not_recreate_missing_lock(start: Start) -> None:
    state, attempt, _, _ = start
    prepare_codex_home(*start, auth_dir=None)
    lock = state / "attempt-checkout-locks" / attempt
    lock.unlink()
    with pytest.raises(ValueError):
        verified_codex_home(*start, auth_dir=None)
    assert not lock.exists()


def test_ui_accepts_local_skills_created_by_server(start: Start) -> None:
    shared = start[3]
    (shared / "skills").rmdir()
    paths = prepare_codex_home(*start, auth_dir=None)
    (paths.home / "skills" / ".system").mkdir(parents=True)
    assert verified_codex_home(*start, auth_dir=None) == paths


def test_ui_refuses_unconfigured_skills_link(start: Start) -> None:
    shared = start[3]
    (shared / "skills").rmdir()
    paths = prepare_codex_home(*start, auth_dir=None)
    (paths.home / "skills").symlink_to(shared)
    with pytest.raises(ValueError):
        verified_codex_home(*start, auth_dir=None)


def test_refuse_unrecorded_sibling_checkout(start: Start) -> None:
    state, attempt, checkout, shared = start
    sibling = checkout.with_name(f"worker-{attempt}")
    sibling.mkdir(mode=0o700)
    with pytest.raises(ValueError, match="matching ready checkout"):
        prepare_codex_home(state, attempt, sibling, shared, auth_dir=None)
    assert not (shared / "sessions").exists()


def test_archive_collision_rolls_back_only_new_directories(start: Start) -> None:
    _, attempt, checkout, shared = start
    active = shared / "sessions"
    active.mkdir()
    existing = shared / "archived_sessions" / f"worker-{attempt}"
    existing.mkdir(parents=True, mode=0o700)
    (existing / "record").write_text("original")
    with pytest.raises(ValueError):
        prepare_codex_home(*start, auth_dir=None)
    assert list(active.iterdir()) == []
    assert not spore_checkout.codex_home_path(checkout).exists()
    assert (existing / "record").read_text() == "original"


def test_failed_commit_rolls_back_preparation_for_retry(start: Start) -> None:
    state, _, checkout, shared = start
    with transaction(state, initialize=False) as db:
        db.execute(codex_worker_home.SCHEMA)
        db.execute(
            "CREATE TABLE deferred_error (id TEXT REFERENCES attempts(attempt_id) "
            "DEFERRABLE INITIALLY DEFERRED)"
        )
        db.execute(
            "CREATE TRIGGER fail_commit AFTER INSERT ON attempt_codex_homes "
            "BEGIN INSERT INTO deferred_error VALUES ('missing'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        prepare_codex_home(*start, auth_dir=None)
    assert not spore_checkout.codex_home_path(checkout).exists()
    assert not (shared / "sessions").exists()
    assert not (shared / "archived_sessions").exists()
    with transaction(state, initialize=False) as db:
        db.execute("DROP TRIGGER fail_commit")
    paths = prepare_codex_home(*start, auth_dir=None)
    assert verified_codex_home(*start, auth_dir=None) == paths
