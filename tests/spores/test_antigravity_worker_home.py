import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from slimemold.adapters.antigravity import agy_transcript
from slimemold.spores import antigravity_worker_home, attempt_origin, spore_checkout
from slimemold.spores.antigravity_worker_home import (
    AUTH_FILE,
    prepare_antigravity_home,
    verified_antigravity_home,
)
from slimemold.spores.dispatch import Request, begin_attempt, record_request, transaction
from spores.test_attempt_checkout_cleanup import SandboxEnv, _prepare_checkout
from spores.test_attempt_checkout_cleanup import sandbox_env as sandbox_env  # noqa: PLC0414

type Start = tuple[Path, str, Path, Path]


def _seed_shared(shared: Path) -> None:
    cfg = shared / ".gemini/config"
    cli = shared / ".gemini/antigravity-cli"
    (cfg / "skills/example").mkdir(parents=True)
    (cfg / "agents").mkdir(parents=True)
    (cfg / "projects").mkdir(parents=True)
    (cli / "cache").mkdir(parents=True)
    (shared / ".gemini/AGENTS.md").write_text("root agents")
    (shared / ".gemini/GEMINI.md").write_text("root gemini")
    (cfg / "hooks.json").write_text("{}")
    (cfg / "AGENTS.md").write_text("cfg agents")
    (cfg / "GEMINI.md").write_text("cfg gemini")
    (cfg / "config.json").write_text("{}")
    (cfg / "mcp_config.json").write_text("{}")
    (cfg / ".migrated").write_text("")
    (cfg / "skills/example/run.sh").write_text("#!/bin/sh\n")
    (cfg / "skills/example/run.sh").chmod(0o755)
    (cfg / "agents/perm.md").write_text("excluded")
    (cfg / "projects/default.json").write_text("excluded")
    (cli / "settings.json").write_text('{"enableTerminalSandbox": true}')
    (cli / "cache/onboarding.json").write_text('{"enterpriseOnboardingComplete": true}')


@pytest.fixture
def start(sandbox_env: SandboxEnv) -> Start:
    state = sandbox_env.state
    receipt = record_request(state, Request("project", "task", "lead", "profile", "Brief"))
    attempt = begin_attempt(state, receipt).id
    shared = state.parent.resolve() / "shared"
    shared.mkdir(mode=0o700)
    _seed_shared(shared)
    return state, attempt, _prepare_checkout(sandbox_env, attempt), shared


def _record_origin(state: Path, attempt: str, app_home: Path, session: str) -> None:
    with transaction(state, initialize=False) as db:
        start = attempt_origin.OriginStart(
            attempt, (f"spore-{attempt}", "antigravity", attempt), 9999999999
        )
        attempt_origin.reserve(db, state, start, app_home=app_home)
        db.execute(
            "UPDATE attempt_origin_starts SET pid=1, started_at=1, native_session_id=? WHERE attempt_id=?",
            (session, attempt),
        )


def test_private_home_seeds_expected_files_and_rechecks(start: Start) -> None:
    _, attempt, checkout, shared = start
    auth = shared.parent / "auth"
    auth.mkdir(mode=0o700)
    (auth / AUTH_FILE).write_text("{}")
    (auth / AUTH_FILE).chmod(0o600)

    home = prepare_antigravity_home(*start, auth_dir=auth)
    assert home.home == checkout.with_name(f".{checkout.name}.antigravity")
    assert stat.S_IMODE(home.home.stat().st_mode) == 0o700
    assert (home.home / ".gemini/AGENTS.md").read_text() == "root agents"
    assert (home.home / ".gemini/GEMINI.md").read_text() == "root gemini"
    assert (home.home / ".gemini/config/hooks.json").read_text() == "{}"
    assert (home.home / ".gemini/config/AGENTS.md").read_text() == "cfg agents"
    assert (home.home / ".gemini/config/GEMINI.md").read_text() == "cfg gemini"
    assert (home.home / ".gemini/config/config.json").read_text() == "{}"
    assert (home.home / ".gemini/config/mcp_config.json").read_text() == "{}"
    assert (home.home / ".gemini/config/.migrated").exists()
    assert (home.home / ".gemini/config/skills/example/run.sh").stat().st_mode & 0o100
    assert not (home.home / ".gemini/config/agents").exists()
    assert not (home.home / ".gemini/config/projects").exists()
    assert (home.home / ".gemini/antigravity-cli/settings.json").exists()
    assert (home.home / ".gemini/antigravity-cli/cache/onboarding.json").exists()
    assert (home.home / ".gemini/antigravity-cli" / AUTH_FILE).readlink() == auth / AUTH_FILE
    assert home.home / ".gemini/config/hooks.json" in home.readonly_files
    assert home.home / ".gemini/config/skills" in home.readonly_files
    assert home.home / ".gemini/antigravity-cli/settings.json" in home.readonly_files
    assert not (home.home / ".gemini/antigravity-cli/brain").exists()
    assert prepare_antigravity_home(*start, auth_dir=auth) == home
    assert verified_antigravity_home(*start, auth_dir=auth) == home
    assert attempt


@pytest.mark.parametrize("kind", ["existing", "link", "writable", "config-link"])
def test_prepare_refuses_unsafe_homes_and_links(start: Start, kind: str) -> None:
    state, attempt, checkout, shared = start
    other = shared.parent / "other"
    other.mkdir(mode=0o700)
    if kind == "existing":
        checkout.with_name(f".{checkout.name}.antigravity").mkdir(mode=0o700)
    elif kind == "link":
        alias = shared.parent / "alias"
        alias.symlink_to(other)
        shared = alias
    elif kind == "writable":
        shared.chmod(0o777)
    else:
        (shared / ".gemini/config/extra").symlink_to(other)
        (shared / ".gemini/config/skills/bad-link").symlink_to(other)
    with pytest.raises(ValueError):
        prepare_antigravity_home(state, attempt, checkout, shared, auth_dir=None)


def test_prepare_refuses_foreign_owner(start: Start, monkeypatch: pytest.MonkeyPatch) -> None:
    state, attempt, checkout, shared = start
    real_fstat = os.fstat
    target_id = spore_checkout.identity(shared.stat())

    def fake_fstat(fd: int) -> os.stat_result:
        info = real_fstat(fd)
        if spore_checkout.identity(info) == target_id:
            return os.stat_result((*info[:4], os.getuid() + 1000, *info[5:10]))
        return info

    monkeypatch.setattr(os, "fstat", fake_fstat)
    with pytest.raises(ValueError, match="unsafe shared Antigravity home"):
        prepare_antigravity_home(state, attempt, checkout, shared, auth_dir=None)


@pytest.mark.parametrize("kind", ["home", "auth-link", "auth-unexpected", "auth-mismatch"])
def test_recheck_refuses_changed_home(start: Start, kind: str) -> None:
    state, attempt, checkout, shared = start
    auth = shared.parent / "auth"
    auth.mkdir(mode=0o700)
    (auth / AUTH_FILE).write_text("{}")
    chosen_auth = auth if kind in {"auth-link", "auth-mismatch"} else None
    home = prepare_antigravity_home(state, attempt, checkout, shared, auth_dir=chosen_auth)
    if kind == "home":
        home.home.rename(home.home.with_suffix(".old"))
        home.home.mkdir(mode=0o700)
    elif kind == "auth-link":
        token = home.home / ".gemini/antigravity-cli" / AUTH_FILE
        token.unlink()
        token.write_text("{}")
    elif kind == "auth-unexpected":
        (home.home / ".gemini/antigravity-cli" / AUTH_FILE).write_text("{}")
    else:
        other = shared.parent / "other-auth"
        other.mkdir(mode=0o700)
        with pytest.raises(ValueError, match="no matching recorded Antigravity home"):
            verified_antigravity_home(state, attempt, checkout, shared, auth_dir=other)
        return
    with pytest.raises((OSError, ValueError)):
        verified_antigravity_home(state, attempt, checkout, shared, auth_dir=chosen_auth)


def test_cleanup_promotes_uuid_records_and_updates_managed_home(
    start: Start, sandbox_env: SandboxEnv
) -> None:
    state, attempt, _checkout, shared = start
    home = prepare_antigravity_home(*start, auth_dir=None)
    session = str(uuid4())
    _record_origin(state, attempt, home.home, session)
    cli = home.home / ".gemini/antigravity-cli"
    logs = cli / "brain" / session / ".system_generated/logs"
    logs.mkdir(parents=True)
    transcript = logs / "transcript_full.jsonl"
    transcript.write_text('{"ok": true}\n')
    (cli / "conversations").mkdir()
    (cli / "conversations" / f"{session}.db").write_text("db")
    (cli / "annotations").mkdir()
    (cli / "annotations" / f"{session}.pbtxt").write_text("title")
    (cli / "ephemeral").mkdir()
    (cli / "ephemeral/state.json").write_text("{}")

    held = spore_checkout.cleanup(state, attempt, sandbox_env.env, exited=lambda _: False)
    assert held is not None and held["state"] == "retained"
    assert home.home.is_dir()

    result = spore_checkout.cleanup(state, attempt, sandbox_env.env, exited=lambda _: True)
    assert result is not None and result["state"] == "removed"
    assert not home.home.exists()
    shared_cli = shared / ".gemini/antigravity-cli"
    assert (
        shared_cli / "brain" / session / ".system_generated/logs/transcript_full.jsonl"
    ).read_text() == '{"ok": true}\n'
    assert (shared_cli / "conversations" / f"{session}.db").read_text() == "db"
    assert (shared_cli / "annotations" / f"{session}.pbtxt").read_text() == "title"
    assert not (shared_cli / "ephemeral").exists()
    with transaction(state, initialize=False, read_only=True) as db:
        recorded_home = attempt_origin.managed_home(db, attempt)
    assert recorded_home == shared
    assert (
        agy_transcript.snapshot(agy_transcript.transcript_path(recorded_home, session)) is not None
    )


def test_prepare_refuses_different_filesystem(
    start: Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, attempt, checkout, shared = start
    real_fstat = os.fstat
    shared_ino = shared.stat().st_ino

    def fake_fstat(fd: int) -> object:
        info = real_fstat(fd)
        if info.st_ino == shared_ino:
            return SimpleNamespace(
                st_mode=info.st_mode,
                st_uid=info.st_uid,
                st_gid=info.st_gid,
                st_dev=info.st_dev + 1,
                st_ino=info.st_ino,
                st_nlink=info.st_nlink,
                st_size=info.st_size,
            )
        return info

    monkeypatch.setattr(os, "fstat", fake_fstat)
    with pytest.raises(ValueError, match="same filesystem"):
        prepare_antigravity_home(state, attempt, checkout, shared, auth_dir=None)


@pytest.mark.parametrize(
    "stop_after",
    ["brain-rename", "annotation-link", "annotation-unlink", "db-link"],
)
def test_promotion_resumes_after_stop_at_each_step(
    start: Start, monkeypatch: pytest.MonkeyPatch, stop_after: str
) -> None:
    _state, _attempt, _checkout, shared = start
    home = prepare_antigravity_home(*start, auth_dir=None)
    session = str(uuid4())
    cli = home.home / ".gemini/antigravity-cli"
    logs = cli / "brain" / session / ".system_generated/logs"
    logs.mkdir(parents=True)
    (logs / "transcript_full.jsonl").write_text('{"n": 1}\n')
    (cli / "annotations").mkdir()
    (cli / "annotations" / f"{session}.pbtxt").write_text("title")
    (cli / "conversations").mkdir()
    (cli / "conversations" / f"{session}.db").write_text("db-bytes")

    real_rename = os.rename
    real_link = os.link
    real_unlink = os.unlink
    order: list[str] = []

    def stop_rename(*args: object, **kwargs: object) -> None:
        real_rename(*args, **kwargs)  # type: ignore[arg-type]
        order.append("brain")
        if stop_after == "brain-rename":
            raise RuntimeError("stopped")

    def stop_link(*args: object, **kwargs: object) -> None:
        real_link(*args, **kwargs)  # type: ignore[arg-type]
        name = str(args[0])
        order.append(f"link:{name}")
        if stop_after == "annotation-link" and name.endswith(".pbtxt"):
            raise RuntimeError("stopped")
        if stop_after == "db-link" and name.endswith(".db"):
            raise RuntimeError("stopped")

    def stop_unlink(*args: object, **kwargs: object) -> None:
        real_unlink(*args, **kwargs)  # type: ignore[arg-type]
        name = str(args[0])
        order.append(f"unlink:{name}")
        if stop_after == "annotation-unlink" and name.endswith(".pbtxt"):
            raise RuntimeError("stopped")

    with (
        spore_checkout.opened_directory(home.home) as home_fd,
        monkeypatch.context() as patch,
    ):
        patch.setattr(os, "rename", stop_rename)
        patch.setattr(os, "link", stop_link)
        patch.setattr(os, "unlink", stop_unlink)
        with pytest.raises(RuntimeError, match="stopped"):
            antigravity_worker_home._promote_conversations(home_fd, shared)
    assert order[0] == "brain"
    with spore_checkout.opened_directory(home.home) as home_fd:
        antigravity_worker_home._promote_conversations(home_fd, shared)
    shared_cli = shared / ".gemini/antigravity-cli"
    assert (
        shared_cli / "brain" / session / ".system_generated/logs/transcript_full.jsonl"
    ).read_text() == '{"n": 1}\n'
    assert (shared_cli / "annotations" / f"{session}.pbtxt").read_text() == "title"
    assert (shared_cli / "conversations" / f"{session}.db").read_text() == "db-bytes"
    assert not (cli / "brain" / session).exists()
    assert not (cli / "annotations" / f"{session}.pbtxt").exists()
    assert not (cli / "conversations" / f"{session}.db").exists()


@pytest.mark.parametrize(
    "case",
    [
        "side-wal",
        "side-shm",
        "side-journal",
        "existing-brain-only",
        "existing-annotation-only",
        "existing-db-with-extras",
        "batch-with-other-valid",
    ],
)
def test_cleanup_refuses_conflicting_or_incomplete_conversations_before_any_move(
    start: Start, sandbox_env: SandboxEnv, case: str
) -> None:
    state, attempt, checkout, shared = start
    home = prepare_antigravity_home(state, attempt, checkout, shared, auth_dir=None)
    existing = str(uuid4())
    own = str(uuid4())
    _record_origin(state, attempt, home.home, own)
    cli = home.home / ".gemini/antigravity-cli"
    shared_cli = shared / ".gemini/antigravity-cli"
    (shared_cli / "conversations").mkdir(parents=True)
    (shared_cli / "conversations" / f"{existing}.db").write_text("existing-db")
    if case.startswith("side-"):
        suffix = case.removeprefix("side-")
        (cli / "conversations").mkdir()
        (cli / "conversations" / f"{existing}.db-{suffix}").write_text("side")
    elif case == "existing-brain-only":
        (cli / "brain" / existing).mkdir(parents=True)
        (cli / "brain" / existing / "note.txt").write_text("extra")
    elif case == "existing-annotation-only":
        (cli / "annotations").mkdir()
        (cli / "annotations" / f"{existing}.pbtxt").write_text("extra")
    else:
        (cli / "brain" / existing).mkdir(parents=True)
        (cli / "brain" / existing / "note.txt").write_text("new")
        (cli / "annotations").mkdir()
        (cli / "annotations" / f"{existing}.pbtxt").write_text("new-ann")
        (cli / "conversations").mkdir()
        (cli / "conversations" / f"{existing}.db").write_text("new-db")
        if case == "batch-with-other-valid":
            (cli / "brain" / own).mkdir(parents=True)
            (cli / "brain" / own / "note.txt").write_text("own")
            (cli / "conversations" / f"{own}.db").write_text("own-db")

    result = spore_checkout.cleanup(state, attempt, sandbox_env.env, exited=lambda _: True)
    assert result is not None and result["state"] == "retained"
    assert (shared_cli / "conversations" / f"{existing}.db").read_text() == "existing-db"
    assert not (shared_cli / "brain" / existing).exists()
    assert not (shared_cli / "annotations" / f"{existing}.pbtxt").exists()
    assert not (shared_cli / "conversations" / f"{own}.db").exists()
    assert not (shared_cli / "brain" / own).exists()
    assert [p.name for p in (shared_cli / "conversations").iterdir()] == [f"{existing}.db"]
    with transaction(state, initialize=False, read_only=True) as db:
        assert attempt_origin.managed_home(db, attempt) == home.home


@pytest.mark.parametrize(
    "case", ["non-uuid", "symlink", "hardlink", "collision-file", "collision-dir", "auth-replaced"]
)
def test_cleanup_retains_private_home_on_unsafe_or_conflicting_state(
    start: Start, sandbox_env: SandboxEnv, case: str
) -> None:
    state, attempt, checkout, shared = start
    auth = shared.parent / "auth"
    if case == "auth-replaced":
        auth.mkdir(mode=0o700)
        (auth / AUTH_FILE).write_text("orig")
    home = prepare_antigravity_home(
        state, attempt, checkout, shared, auth_dir=auth if case == "auth-replaced" else None
    )
    session = str(uuid4())
    _record_origin(state, attempt, home.home, session)
    cli = home.home / ".gemini/antigravity-cli"
    shared_cli = shared / ".gemini/antigravity-cli"
    if case == "non-uuid":
        (cli / "brain/not-a-uuid").mkdir(parents=True)
    elif case == "symlink":
        target = shared.parent / "outside"
        target.write_text("secret")
        (cli / "brain" / session).mkdir(parents=True)
        (cli / "brain" / session / "leak").symlink_to(target)
    elif case == "hardlink":
        extra = home.home / "extra"
        extra.write_text("dup")
        (cli / "conversations").mkdir()
        os.link(extra, cli / "conversations" / f"{session}.db")
    elif case == "collision-file":
        (cli / "conversations").mkdir()
        (cli / "conversations" / f"{session}.db").write_text("new")
        (shared_cli / "conversations").mkdir(parents=True)
        (shared_cli / "conversations" / f"{session}.db").write_text("existing")
    elif case == "collision-dir":
        (cli / "brain" / session).mkdir(parents=True)
        (cli / "brain" / session / "a.txt").write_text("new")
        (shared_cli / "brain" / session).mkdir(parents=True)
        (shared_cli / "brain" / session / "a.txt").write_text("existing")
    else:
        token = cli / AUTH_FILE
        token.unlink()
        token.write_text("renewed-local")

    result = spore_checkout.cleanup(state, attempt, sandbox_env.env, exited=lambda _: True)
    assert result is not None and result["state"] == "retained"
    assert home.home.is_dir()
    if case == "collision-file":
        assert (shared_cli / "conversations" / f"{session}.db").read_text() == "existing"
    if case == "collision-dir":
        assert (shared_cli / "brain" / session / "a.txt").read_text() == "existing"
    if case == "auth-replaced":
        assert (cli / AUTH_FILE).read_text() == "renewed-local"
    with transaction(state, initialize=False, read_only=True) as db:
        assert attempt_origin.managed_home(db, attempt) == home.home


def test_private_home_strips_exit_hooks_without_changing_shared_file(start: Start) -> None:
    _state, _attempt, _checkout, shared = start
    hooks_path = shared / ".gemini/config/hooks.json"
    exit_handler = {
        "type": "command",
        "command": "/opt/bin/python -I -m slimemold.antigravity_exit_hook",
        "timeout": 5,
    }
    hooks = {
        "hooklinesinker": {"SessionStart": [{"type": "command", "command": "/opt/bin/hls ingest"}]},
        "zz-callboard-autojoin": {
            "SessionStart": [
                {"type": "command", "command": "/opt/bin/python -I -m slimemold.antigravity_hook"}
            ]
        },
        "slimemold-exit": {
            "PreInvocation": [exit_handler],
            "PreToolUse": [{"matcher": ".*", "hooks": [exit_handler]}],
            "Stop": [exit_handler],
        },
        "mixed": {
            "PreToolUse": [
                {
                    "matcher": ".*",
                    "hooks": [exit_handler, {"type": "command", "command": "/opt/bin/keep"}],
                }
            ]
        },
    }
    hooks_path.write_text(json.dumps(hooks))

    home = prepare_antigravity_home(*start, auth_dir=None)
    seeded = json.loads((home.home / ".gemini/config/hooks.json").read_text())
    assert set(seeded) == {"hooklinesinker", "zz-callboard-autojoin", "mixed"}
    assert seeded["mixed"] == {
        "PreToolUse": [
            {"matcher": ".*", "hooks": [{"type": "command", "command": "/opt/bin/keep"}]}
        ]
    }
    assert json.loads(hooks_path.read_text()) == hooks


@pytest.mark.parametrize("suffix", ["-journal", "-wal", "-shm"])
def test_cleanup_refuses_destination_recovery_files_before_any_move(
    start: Start, sandbox_env: SandboxEnv, suffix: str
) -> None:
    state, attempt, checkout, shared = start
    home = prepare_antigravity_home(state, attempt, checkout, shared, auth_dir=None)
    target = str(uuid4())
    other = str(uuid4())
    _record_origin(state, attempt, home.home, target)
    cli = home.home / ".gemini/antigravity-cli"
    shared_cli = shared / ".gemini/antigravity-cli"
    (cli / "conversations").mkdir()
    (cli / "conversations" / f"{target}.db").write_text("target-db")
    (cli / "brain" / target).mkdir(parents=True)
    (cli / "brain" / target / "note.txt").write_text("target")
    (cli / "conversations" / f"{other}.db").write_text("other-db")
    (cli / "brain" / other).mkdir(parents=True)
    (cli / "brain" / other / "note.txt").write_text("other")
    (shared_cli / "conversations").mkdir(parents=True)
    (shared_cli / "conversations" / f"{target}.db{suffix}").write_text("recovery")

    result = spore_checkout.cleanup(state, attempt, sandbox_env.env, exited=lambda _: True)
    assert result is not None and result["state"] == "retained"
    assert home.home.is_dir()
    assert checkout.is_dir()
    assert not (shared_cli / "conversations" / f"{target}.db").exists()
    assert not (shared_cli / "conversations" / f"{other}.db").exists()
    assert not (shared_cli / "brain" / target).exists()
    assert not (shared_cli / "brain" / other).exists()
    assert [p.name for p in (shared_cli / "conversations").iterdir()] == [f"{target}.db{suffix}"]


def test_cleanup_allows_destination_recovery_files_when_db_is_same_link(
    start: Start, sandbox_env: SandboxEnv
) -> None:
    state, attempt, checkout, shared = start
    home = prepare_antigravity_home(state, attempt, checkout, shared, auth_dir=None)
    session = str(uuid4())
    _record_origin(state, attempt, home.home, session)
    cli = home.home / ".gemini/antigravity-cli"
    shared_cli = shared / ".gemini/antigravity-cli"
    (cli / "conversations").mkdir()
    src_db = cli / "conversations" / f"{session}.db"
    src_db.write_text("db-bytes")
    (shared_cli / "conversations").mkdir(parents=True)
    dst_db = shared_cli / "conversations" / f"{session}.db"
    os.link(src_db, dst_db)
    (shared_cli / "conversations" / f"{session}.db-wal").write_text("wal")

    result = spore_checkout.cleanup(state, attempt, sandbox_env.env, exited=lambda _: True)
    assert result is not None and result["state"] == "removed"
    assert not home.home.exists()
    assert dst_db.read_text() == "db-bytes"
    assert (shared_cli / "conversations" / f"{session}.db-wal").read_text() == "wal"
