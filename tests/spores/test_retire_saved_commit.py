import json
import os
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from fixtures.dispatch_fixture import STAMP, Worker, ready_worker
from fixtures.non_temp import non_temp_dir
from slimemold import cli
from slimemold.commands import common as _cmd_common
from slimemold.runtime.bindings import BINDINGS_FILE
from slimemold.runtime.self_exit import Process
from slimemold.spores import (
    attempt_exit,
    attempt_opencode,
    attempt_origin,
    attempt_origin_shutdown,
    attempt_retire,
    failed_start,
    opencode_control,
    spore_checkout,
)
from slimemold.spores.dispatch import Request, begin_attempt, record_request, transaction
from slimemold.spores.origin_terminal import Identity, Pane, TerminalWitness
from spores.test_spore_sandbox import git


@dataclass(frozen=True)
class RetireEnv:
    home: Path
    state: Path
    root: Path
    origin: Path
    env: dict[str, str]


@pytest.fixture
def retire_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[RetireEnv]:
    with non_temp_dir("spore-retire-saved-") as base:
        home = tmp_path / "home"
        state = home / ".local/state/slimemold/clock"
        state.mkdir(parents=True, mode=0o700)
        bindings = home / ".local/state" / BINDINGS_FILE
        bindings.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        bindings.touch(mode=0o600)
        root = base / "checkouts"
        root.mkdir(mode=0o700)
        origin = tmp_path / "origin"
        origin.mkdir()
        git(origin, "init", "-b", "trunk")
        (origin / "README.md").write_text("hello\n", encoding="utf-8")
        git(origin, "add", "README.md")
        git(origin, "commit", "-m", "initial")
        env = {
            "PATH": os.defpath,
            "HOME": str(home),
            "XDG_STATE_HOME": str(home / ".local/state"),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setattr(_cmd_common, "calling_agent", lambda _bindings=None: "lead")
        yield RetireEnv(home, state, root, origin, env)


def _exit_worker(worker: Worker) -> None:
    worker.table = {
        1: Process(0, STAMP, "/init"),
        os.getpid(): Process(1, STAMP, "tool"),
    }


def _retired_worker(  # noqa: PLR0913
    renv: RetireEnv,
    monkeypatch: pytest.MonkeyPatch,
    *,
    task: str,
    exited: bool = True,
    with_checkout: bool = True,
    first_pid: int = 10,
) -> tuple[Worker, Path | None]:
    worker = Worker(renv.state, "pi", monkeypatch, task=task, first_process=(first_pid, STAMP))
    checkout: Path | None = None
    if with_checkout:
        checkout = spore_checkout.prepare(
            renv.state,
            worker.attempt,
            renv.root,
            renv.origin.as_uri(),
            "fixture-digest",
            renv.env,
        ).path
    ready_worker(worker, monkeypatch)
    if exited:
        _exit_worker(worker)
    result = attempt_retire.retire(renv.state, worker.attempt, lambda: "lead")
    assert (result.exited_at is not None) is exited
    return worker, checkout


def _amend_and_push(checkout: Path, branch: str = "saved") -> tuple[str, str]:
    git(checkout, "switch", "-c", branch)
    (checkout / "work.txt").write_text("draft\n", encoding="utf-8")
    git(checkout, "add", "work.txt")
    git(checkout, "commit", "-m", "first draft")
    obsolete = git(checkout, "rev-parse", "HEAD")
    (checkout / "work.txt").write_text("final\n", encoding="utf-8")
    git(checkout, "add", "work.txt")
    git(checkout, "commit", "--amend", "-m", "final saved work")
    saved = git(checkout, "rev-parse", "HEAD")
    assert obsolete != saved
    git(checkout, "push", "origin", branch)
    return obsolete, saved


def _run_retire(
    capsys: pytest.CaptureFixture[str],
    attempt: str,
    *extra: str,
) -> tuple[int, str, str]:
    code = cli.main(["spore", "retire", attempt, *extra])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_retire_with_saved_commit_removes_checkout_after_amended_commit(
    retire_env: RetireEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    worker, checkout = _retired_worker(retire_env, monkeypatch, task="amended-saved")
    assert checkout is not None
    _, saved = _amend_and_push(checkout)

    code1, out1, err1 = _run_retire(capsys, worker.attempt)
    assert code1 == 0, err1
    first = json.loads(out1)
    assert first["state"] == "exited"
    assert first["checkout"]["state"] == "retained"
    assert "reflog HEAD" in first["checkout"]["detail"]
    assert checkout.is_dir()

    code2, out2, err2 = _run_retire(capsys, worker.attempt, "--saved-commit", saved)
    assert code2 == 0, err2
    second = json.loads(out2)
    assert second["state"] == "exited"
    assert second["checkout"] == {"path": str(checkout), "state": "removed"}
    assert not checkout.exists()
    with transaction(retire_env.state, initialize=False, read_only=True) as db:
        assert not db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' "
            "AND name='attempt_checkout_saved_commits'"
        ).fetchone()


UNSAVED_CASES = [
    ("modified", "uncommitted changes"),
    ("staged", "staged changes"),
    ("untracked", "uncommitted changes"),
    ("stash", "stash"),
    ("stash-log", "stash"),
    ("stash-log-deleted", "stash"),
    ("merge-op", "Git operation in progress"),
    ("head-unpushed", "'HEAD'"),
    ("side-branch", "refs/heads/side"),
]


@pytest.mark.parametrize(
    ("case", "expected"),
    UNSAVED_CASES,
    ids=[
        "modified",
        "staged",
        "untracked",
        "pushed-stash",
        "orphaned-stash-log",
        "stash-log-delete-entry",
        "merge-in-progress",
        "head-unpushed",
        "side-branch-unpushed",
    ],
)
def test_retire_saved_commit_keeps_checkout_for_unsaved_state(
    retire_env: RetireEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
    expected: str,
) -> None:
    worker, checkout = _retired_worker(retire_env, monkeypatch, task=f"keep-{case}")
    assert checkout is not None
    _, saved = _amend_and_push(checkout)
    if case == "modified":
        (checkout / "work.txt").write_text("edited\n", encoding="utf-8")
    elif case == "staged":
        (checkout / "staged.txt").write_text("staged\n", encoding="utf-8")
        git(checkout, "add", "staged.txt")
    elif case == "untracked":
        (checkout / "notes.txt").write_text("untracked\n", encoding="utf-8")
    elif case == "stash":
        (checkout / "scratch.txt").write_text("stashed\n", encoding="utf-8")
        git(checkout, "stash", "push", "--include-untracked")
        git(checkout, "push", "origin", "refs/stash:refs/archive/stash")
    elif case == "stash-log":
        (checkout / "scratch.txt").write_text("stashed\n", encoding="utf-8")
        git(checkout, "stash", "push", "--include-untracked")
        stash_log = checkout / ".git/logs/refs/stash"
        saved_log = stash_log.read_bytes()
        git(checkout, "update-ref", "-d", "refs/stash")
        stash_log.parent.mkdir(parents=True, exist_ok=True)
        stash_log.write_bytes(saved_log)
    elif case == "stash-log-deleted":
        stash_log = checkout / ".git/logs/refs/stash"
        stash_log.parent.mkdir(parents=True, exist_ok=True)
        stash_log.write_bytes(
            f"{saved} {'0' * 40} Fixture <fixture@example.test> 1767225600 +0000\tdrop\n".encode(
                "ascii"
            )
        )
    elif case == "merge-op":
        (checkout / ".git/MERGE_HEAD").write_text(f"{saved}\n", encoding="utf-8")
    elif case == "head-unpushed":
        git(checkout, "commit", "--allow-empty", "-m", "rewritten local HEAD")
    elif case == "side-branch":
        git(checkout, "branch", "side")
        git(checkout, "switch", "side")
        git(checkout, "commit", "--allow-empty", "-m", "unpushed side branch")
        git(checkout, "switch", "saved")

    code, out, err = _run_retire(capsys, worker.attempt, "--saved-commit", saved)
    assert code == 0, err
    payload = json.loads(out)
    assert payload["checkout"]["state"] == "retained"
    detail = payload["checkout"]["detail"]
    assert expected in detail
    assert spore_checkout.RETRY_SAVED_COMMIT in detail
    assert checkout.is_dir()


def test_retire_saved_commit_keeps_checkout_for_running_process(
    retire_env: RetireEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    worker, checkout = _retired_worker(retire_env, monkeypatch, task="running-process")
    assert checkout is not None
    _, saved = _amend_and_push(checkout)
    monkeypatch.setattr(attempt_retire, "remaining_processes", lambda _launch: (10,))

    code, out, err = _run_retire(capsys, worker.attempt, "--saved-commit", saved)
    assert code == 0, err
    payload = json.loads(out)
    assert payload["checkout"]["state"] == "retained"
    assert "startup processes exit" in payload["checkout"]["detail"]
    assert spore_checkout.RETRY_SAVED_COMMIT in payload["checkout"]["detail"]
    assert checkout.is_dir()


def test_retire_saved_commit_keeps_checkout_when_origin_lacks_commit_or_not_commit(
    retire_env: RetireEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    worker, checkout = _retired_worker(retire_env, monkeypatch, task="origin-missing")
    assert checkout is not None
    obsolete, _ = _amend_and_push(checkout)

    code1, out1, err1 = _run_retire(capsys, worker.attempt, "--saved-commit", obsolete)
    assert code1 == 0, err1
    first = json.loads(out1)
    assert first["checkout"]["state"] == "retained"
    assert "not reachable on the checkout's origin" in first["checkout"]["detail"]
    assert spore_checkout.RETRY_SAVED_COMMIT in first["checkout"]["detail"]
    assert checkout.is_dir()

    tree_oid = git(retire_env.origin, "rev-parse", "trunk^{tree}")
    code2, out2, err2 = _run_retire(capsys, worker.attempt, "--saved-commit", tree_oid)
    assert code2 == 0, err2
    second = json.loads(out2)
    assert second["checkout"]["state"] == "retained"
    assert "not a commit on the checkout's origin" in second["checkout"]["detail"]
    assert spore_checkout.RETRY_SAVED_COMMIT in second["checkout"]["detail"]
    assert checkout.is_dir()


@pytest.mark.parametrize(
    "bad_oid",
    ["abc123", "A" * 40, "0" * 40, "g" * 40],
    ids=["short", "uppercase", "zeroes", "non-hex"],
)
def test_retire_rejects_invalid_saved_commit_id(
    retire_env: RetireEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bad_oid: str,
) -> None:
    worker, checkout = _retired_worker(
        retire_env, monkeypatch, task=f"bad-oid-{bad_oid[:4].lower()}"
    )
    assert checkout is not None

    code, _, err = _run_retire(capsys, worker.attempt, "--saved-commit", bad_oid)
    assert code == 1
    assert "full lower-case Git commit ID" in err
    assert checkout.is_dir()


def test_retire_saved_commit_checks_lead_exit_and_checkout_presence(
    retire_env: RetireEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    worker, checkout = _retired_worker(retire_env, monkeypatch, task="not-exited", exited=False)
    assert checkout is not None
    _, saved = _amend_and_push(checkout)

    code1, _, err1 = _run_retire(capsys, worker.attempt, "--saved-commit", saved)
    assert code1 == 1
    assert "verified exit" in err1

    _exit_worker(worker)
    attempt_retire.retire(retire_env.state, worker.attempt, lambda: "lead")
    monkeypatch.setattr(_cmd_common, "calling_agent", lambda _bindings=None: "other-lead")
    code2, _, err2 = _run_retire(capsys, worker.attempt, "--saved-commit", saved)
    assert code2 == 1
    assert "dispatching lead" in err2

    monkeypatch.setattr(_cmd_common, "calling_agent", lambda _bindings=None: "lead")
    no_checkout, _ = _retired_worker(
        retire_env,
        monkeypatch,
        task="no-checkout",
        exited=True,
        with_checkout=False,
        first_pid=20,
    )
    code3, _, err3 = _run_retire(capsys, no_checkout.attempt, "--saved-commit", saved)
    assert code3 == 1
    assert "no recorded checkout" in err3


def test_retire_saved_commit_refuses_unretired_attempt(
    retire_env: RetireEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    worker = Worker(
        retire_env.state, "pi", monkeypatch, task="unretired", first_process=(10, STAMP)
    )
    checkout = spore_checkout.prepare(
        retire_env.state,
        worker.attempt,
        retire_env.root,
        retire_env.origin.as_uri(),
        "fixture-digest",
        retire_env.env,
    ).path
    ready_worker(worker, monkeypatch)
    _, saved = _amend_and_push(checkout)

    code, _, err = _run_retire(capsys, worker.attempt, "--saved-commit", saved)
    assert code == 1
    assert "verified exit" in err
    with transaction(retire_env.state, initialize=False, read_only=True) as db:
        assert (
            attempt_retire.load(
                db, worker.attempt, attempt_retire.retirement_target(db, worker.attempt, "lead")
            )
            is None
        )


def test_retire_saved_commit_antigravity_origin_path(
    retire_env: RetireEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    req = Request("project", "agy-retire", "lead", "profile", "brief")
    attempt = begin_attempt(retire_env.state, record_request(retire_env.state, req)).id
    checkout = spore_checkout.prepare(
        retire_env.state,
        attempt,
        retire_env.root,
        retire_env.origin.as_uri(),
        "fixture-digest",
        retire_env.env,
    ).path
    _, saved = _amend_and_push(checkout)
    home = retire_env.home / "agy"
    home.mkdir()
    name = f"spore-{attempt}"
    start = attempt_origin.OriginStart(attempt, (name, "antigravity", attempt), 9_999_999_999)
    witness = TerminalWitness(
        socket=retire_env.home / "agy.tmux",
        source=(1, 2),
        server_birth_us=123_455_000_000,
        pane=Pane(
            session=b"$0",
            pane=b"%1",
            process=Identity(pid=999991, parent=999990, birth_us=123_456_000_000),
            name=name,
        ),
        native=Identity(pid=999992, parent=999991, birth_us=123_457_000_000),
        image="/usr/bin/env",
    )
    with transaction(retire_env.state, initialize=False) as db:
        attempt_origin.reserve(db, retire_env.state, start, app_home=home)
    attempt_origin.remember(retire_env.state, attempt, witness)
    with transaction(retire_env.state, initialize=False) as db:
        stored_start = attempt_origin.stored(db, attempt)
        assert stored_start is not None
        receipt = attempt_origin_shutdown.record(db, stored_start, "retire", None)
    monkeypatch.setattr(
        attempt_origin_shutdown,
        "observe",
        lambda _w: attempt_origin_shutdown.Processes("gone", "gone", "gone"),
    )
    monkeypatch.setattr(attempt_exit, "processes", lambda *, timeout=3: {})

    code1, _, err1 = _run_retire(capsys, attempt, "--saved-commit", saved)
    assert code1 == 1
    assert "verified exit" in err1

    with transaction(retire_env.state, initialize=False) as db:
        attempt_origin_shutdown.save_exit(db, "retire", receipt)

    code2, out2, err2 = _run_retire(capsys, attempt, "--saved-commit", saved)
    assert code2 == 0, err2
    payload = json.loads(out2)
    assert payload["state"] == "exited"
    assert payload["checkout"] == {"path": str(checkout), "state": "removed"}
    assert not checkout.exists()


def _record_root(state: Path, attempt: str, pid: int, started_at: int) -> None:
    with transaction(state, initialize=False) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS attempt_roots ("
            "attempt_id TEXT NOT NULL, role TEXT NOT NULL, pid INTEGER NOT NULL, "
            "started_at INTEGER NOT NULL, PRIMARY KEY (attempt_id, role)) STRICT"
        )
        db.execute(
            "INSERT INTO attempt_roots(attempt_id, role, pid, started_at) VALUES (?,?,?,?)",
            (attempt, "pi", pid, started_at),
        )


def test_retire_saved_commit_keeps_checkout_for_live_recorded_root(
    retire_env: RetireEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    worker, checkout = _retired_worker(retire_env, monkeypatch, task="live-root")
    assert checkout is not None
    _, saved = _amend_and_push(checkout)
    root_pid = 9001
    _record_root(retire_env.state, worker.attempt, root_pid, int(STAMP.timestamp()))
    table = {
        1: Process(0, STAMP, "/init"),
        os.getpid(): Process(1, STAMP, "tool"),
        root_pid: Process(1, STAMP, "pi-root"),
    }
    monkeypatch.setattr(attempt_exit, "snapshot_processes", lambda *, timeout=3.0: table)

    code, out, err = _run_retire(capsys, worker.attempt, "--saved-commit", saved)
    assert code == 0, err
    payload = json.loads(out)
    assert payload["checkout"]["state"] == "retained"
    assert "startup processes exit" in payload["checkout"]["detail"]
    assert spore_checkout.RETRY_SAVED_COMMIT in payload["checkout"]["detail"]
    assert checkout.is_dir()


def test_retire_saved_commit_allows_reused_root_pid_with_new_start_time(
    retire_env: RetireEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    worker, checkout = _retired_worker(retire_env, monkeypatch, task="reused-root-pid")
    assert checkout is not None
    _, saved = _amend_and_push(checkout)
    root_pid = 9002
    _record_root(retire_env.state, worker.attempt, root_pid, int(STAMP.timestamp()))
    newer = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)
    assert newer > STAMP + timedelta(hours=1)
    table = {
        1: Process(0, STAMP, "/init"),
        os.getpid(): Process(1, STAMP, "tool"),
        root_pid: Process(1, newer, "unrelated-process"),
    }
    monkeypatch.setattr(attempt_exit, "snapshot_processes", lambda *, timeout=3.0: table)

    code, out, err = _run_retire(capsys, worker.attempt, "--saved-commit", saved)
    assert code == 0, err
    payload = json.loads(out)
    assert payload["checkout"] == {"path": str(checkout), "state": "removed"}
    assert not checkout.exists()


def test_retire_saved_commit_opencode_path(
    retire_env: RetireEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    req = Request("project", "oc-retire", "lead", "profile", "brief")
    attempt = begin_attempt(retire_env.state, record_request(retire_env.state, req)).id
    checkout = spore_checkout.prepare(
        retire_env.state,
        attempt,
        retire_env.root,
        retire_env.origin.as_uri(),
        "fixture-digest",
        retire_env.env,
    ).path
    _, saved = _amend_and_push(checkout)
    birth = int(STAMP.timestamp())
    with transaction(retire_env.state, initialize=False) as db:
        db.execute(attempt_opencode.SCHEMA)
        db.execute(
            "INSERT INTO attempt_opencode(attempt_id, cwd, deadline, challenge, "
            "tmux_pid, tmux_started_at, pane_pid, pane_started_at, pid, started_at, "
            "session, message_id, delivered, answered, failure) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1,1,NULL)",
            (
                attempt,
                str(checkout),
                9_999_999_999,
                uuid4().hex,
                501,
                birth,
                502,
                birth,
                503,
                birth,
                f"ses_{attempt}",
                uuid4().hex,
            ),
        )
        start = attempt_opencode.stored(db, attempt)
        assert start is not None
        db.execute(attempt_opencode.RETIREMENTS_SCHEMA)
        db.execute(
            "INSERT INTO attempt_opencode_retirements(attempt_id, receipt, session, failed, "
            "launch, requested_at, exited_at) VALUES (?,?,?,0,?,?,NULL)",
            (attempt, uuid4().hex, f"ses_{attempt}", attempt_opencode.signature(start), birth),
        )
    monkeypatch.setattr(failed_start, "recorded_processes", lambda _db, _a, _l=None: ())

    code1, _, err1 = _run_retire(capsys, attempt, "--saved-commit", saved)
    assert code1 == 1
    assert "verified exit" in err1

    with transaction(retire_env.state, initialize=False) as db:
        db.execute(
            "UPDATE attempt_opencode_retirements SET exited_at=? WHERE attempt_id=?",
            (birth + 10, attempt),
        )
    monkeypatch.setattr(opencode_control, "live_generations", lambda _start: ())

    code2, out2, err2 = _run_retire(capsys, attempt, "--saved-commit", saved)
    assert code2 == 0, err2
    payload = json.loads(out2)
    assert payload["state"] == "exited"
    assert payload["checkout"] == {"path": str(checkout), "state": "removed"}
    assert not checkout.exists()


def test_retire_saved_commit_opencode_failed_start_without_records_keeps_checkout(
    retire_env: RetireEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    req = Request("project", "oc-failed-empty", "lead", "profile", "brief")
    attempt = begin_attempt(retire_env.state, record_request(retire_env.state, req)).id
    checkout = spore_checkout.prepare(
        retire_env.state,
        attempt,
        retire_env.root,
        retire_env.origin.as_uri(),
        "fixture-digest",
        retire_env.env,
    ).path
    _, saved = _amend_and_push(checkout)
    birth = int(STAMP.timestamp())
    with transaction(retire_env.state, initialize=False) as db:
        db.execute(attempt_opencode.SCHEMA)
        db.execute(
            "INSERT INTO attempt_opencode(attempt_id, cwd, deadline, challenge, "
            "tmux_pid, tmux_started_at, pane_pid, pane_started_at, pid, started_at, "
            "session, message_id, delivered, answered, failure) "
            "VALUES (?,?,?,?,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,0,0,?)",
            (
                attempt,
                str(checkout),
                9_999_999_999,
                uuid4().hex,
                "could not start the private OpenCode terminal",
            ),
        )
        start = attempt_opencode.stored(db, attempt)
        assert start is not None
        db.execute(attempt_opencode.RETIREMENTS_SCHEMA)
        db.execute(
            "INSERT INTO attempt_opencode_retirements(attempt_id, receipt, session, failed, "
            "launch, requested_at, exited_at) VALUES (?,?,NULL,1,?,?,?)",
            (attempt, uuid4().hex, attempt_opencode.signature(start), birth, birth + 10),
        )
    monkeypatch.setattr(failed_start, "recorded_processes", lambda _db, _a, _l=None: ())
    monkeypatch.setattr(opencode_control, "live_generations", lambda _start: ())

    code, out, err = _run_retire(capsys, attempt, "--saved-commit", saved)
    assert code == 0, err
    payload = json.loads(out)
    assert payload["checkout"]["state"] == "retained"
    assert "startup processes exit" in payload["checkout"]["detail"]
    assert spore_checkout.RETRY_SAVED_COMMIT in payload["checkout"]["detail"]
    assert checkout.is_dir()
