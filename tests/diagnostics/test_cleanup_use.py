import os
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from fixtures.cleanup_fixture import NOTHING
from fixtures.dispatch_fixture import Worker, ready_worker
from fixtures.origin_seed import PROCESS, SESSION, seed
from slimemold.config import service_policy
from slimemold.diagnostics import cleanup_use
from slimemold.diagnostics.cleanup_use import (
    InUse,
    OpenAttempt,
    Place,
    Unknown,
    check_coverage,
    launch_generations,
    open_attempts,
    open_files,
    parse_lsof,
    path_links,
    reason,
    session_paths,
)
from slimemold.runtime.layout import Engine
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process
from slimemold.sessions.attached_records import AttachedRecord, write_record
from slimemold.spores import (
    attempt_opencode,
    attempt_origin,
    attempt_origin_shutdown,
    attempt_retire,
    attempt_start,
    dispatch,
    failed_start,
    retirement_record,
)
from slimemold.spores.attempt_drop import record_drop

HOME = Path("/home/me")
PATH = HOME / "work/widget/task-1"
LSOF = pytest.mark.skipif(
    not (os.access(cleanup_use.LSOF, os.X_OK) or shutil.which("lsof")), reason="needs lsof"
)


def test_lsof_output_keeps_paths_with_their_command() -> None:
    raw = b"p12\ncvim\nfcwd\nn/work/a\nf3\nn/work/a b\nf4\nn*:80\np13\nczsh\nfcwd\nn/work/a\n"

    found = parse_lsof(raw, 1)

    assert (found.pids, found.names) == (
        frozenset({12, 13}),
        {"/work/a": "vim", "/work/a b": "vim"},
    )


def test_folders_this_process_holds_open_are_not_in_use() -> None:
    found = parse_lsof(b"p12\ncpython\nf3\nn/work/a\n", 12)

    assert (found.names, found.own) == ({}, frozenset({"/work/a"}))


@LSOF
def test_lsof_sees_a_working_directory_and_an_open_file(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    (root / "cwd").mkdir()
    held = root / "held.txt"
    held.write_text("x")
    script = f"import sys; f = open({str(held)!r}); print('up', flush=True); sys.stdin.read()"
    with subprocess.Popen(
        [sys.executable, "-c", script],
        cwd=root / "cwd",
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as child:
        assert child.stdout is not None
        child.stdout.readline()
        found = open_files({"PATH": os.environ["PATH"]}, (root,))
        child.communicate(b"")

    assert child.pid in found.pids
    assert {str(root / "cwd"), str(held)} <= found.names.keys()


def fake_lsof(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    script = tmp_path / "lsof"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(0o755)
    monkeypatch.setattr(cleanup_use, "LSOF", str(script))


@pytest.mark.parametrize(
    ("body", "message"),
    [
        pytest.param("exit 1", "lsof exited 1", id="fails"),
        pytest.param("echo p1", "does not show this process", id="incomplete"),
        pytest.param(f"echo p{os.getpid()}", "under that name", id="other-spelling"),
    ],
)
def test_lsof_that_cannot_be_trusted_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str, message: str
) -> None:
    fake_lsof(tmp_path, monkeypatch, body)

    with pytest.raises(Unknown, match=message):
        open_files({"PATH": os.defpath}, (tmp_path,))


def test_lsof_that_hangs_is_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_lsof(tmp_path, monkeypatch, "exec sleep 5")
    monkeypatch.setattr(cleanup_use, "LSOF_SECONDS", 0.2)

    with pytest.raises(Unknown, match="timed out"):
        open_files({"PATH": os.defpath}, (tmp_path,))


def test_live_launch_that_lsof_does_not_show_is_unknown() -> None:
    start = datetime.fromtimestamp(100, UTC)
    table = {7: Process(1, start, "claude")}

    check_coverage([Generation(7, 99)], table, frozenset(), lambda: table)
    with pytest.raises(Unknown, match="live launch"):
        check_coverage([Generation(7, 100)], table, frozenset(), lambda: table)


def test_launch_that_ended_while_lsof_ran_is_no_problem() -> None:
    table = {7: Process(1, datetime.fromtimestamp(100, UTC), "claude")}

    check_coverage([Generation(7, 100)], table, frozenset(), dict)


def attempt(task: str = "x", brief: str = "", checkout: str | None = None) -> InUse:
    return replace(NOTHING, attempts=(OpenAttempt(task, brief, checkout),))


def reporter(*records: Mapping[str, object], problems: Sequence[str] = (), usable: bool = True):  # type: ignore[no-untyped-def]
    return lambda: ({("claude", "s"): list(records)}, list(problems), usable)


def test_folders_of_running_sessions_are_listed() -> None:
    ask = reporter(
        {"running": True, "session": {"cwd": "/work/a"}},
        {"running": False, "session": {"cwd": "/work/b"}},
        {"session": {"cwd": "/work/c"}},
    )

    assert session_paths(ask) == ("/work/a", "/work/c")


@pytest.mark.parametrize(
    ("ask", "message"),
    [
        pytest.param(reporter(problems=["state unreadable"]), "state unreadable", id="problem"),
        pytest.param(reporter(usable=False), "no usable answer", id="unusable"),
        pytest.param(reporter({"running": True, "session": {}}), "which folder", id="no-folder"),
    ],
)
def test_uncertain_session_list_is_unknown(ask: cleanup_use.Reporter, message: str) -> None:
    with pytest.raises(Unknown, match=message):
        session_paths(ask)


def test_only_open_attempts_are_listed(tmp_path: Path) -> None:
    with dispatch.transaction(tmp_path, initialize=True) as db:
        db.execute("CREATE TABLE attempts (attempt_id TEXT PRIMARY KEY, receipt TEXT) STRICT")
        db.execute("CREATE TABLE attempt_acceptances (attempt_id TEXT PRIMARY KEY) STRICT")
        for number, task in ((1, "running"), (2, "accepted")):
            db.execute(
                "INSERT INTO requests VALUES ('widget',?,'lead','worker','brief',?)",
                (task, f"{number:032x}"),
            )
            db.execute("INSERT INTO attempts VALUES (?,?)", (f"{number:032x}", f"{number:032x}"))
        db.execute("INSERT INTO attempt_acceptances VALUES (?)", (f"{2:032x}",))

    assert open_attempts(tmp_path) == (OpenAttempt("running", "brief", None),)


def test_dropped_attempt_is_closed(tmp_path: Path) -> None:
    receipt = dispatch.record_request(
        tmp_path, dispatch.Request("widget", "task", "lead", "worker", "brief")
    )
    attempt_id = dispatch.begin_attempt(tmp_path, receipt).id
    record_drop(tmp_path, attempt_id, "withdrawn", lambda: "lead")

    assert open_attempts(tmp_path) == ()


def test_ready_attempt_stays_open(worker: Worker, monkeypatch: pytest.MonkeyPatch) -> None:
    ready_worker(worker, monkeypatch)

    assert open_attempts(worker.directory) == (OpenAttempt("work", "Fixture", None),)


def test_retirement_requires_verified_exit(worker: Worker, monkeypatch: pytest.MonkeyPatch) -> None:
    ready_worker(worker, monkeypatch)
    with dispatch.transaction(worker.directory, initialize=False) as db:
        target = attempt_retire.retirement_target(db, worker.attempt, "lead")
        attempt_retire.request(db, worker.attempt, target, None)

    assert open_attempts(worker.directory) == (OpenAttempt("work", "Fixture", None),)
    worker.table = {os.getpid(): worker.table[os.getpid()]}
    assert attempt_retire.retire(worker.directory, worker.attempt, lambda: "lead").state == "exited"
    assert open_attempts(worker.directory) == ()


def test_failed_codex_without_a_joined_session_can_have_a_verified_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = Worker(tmp_path, "codex", monkeypatch)
    assert worker.check().state == "waiting"
    with dispatch.transaction(tmp_path, initialize=False) as db:
        db.execute(attempt_start.STARTS)
        db.execute(attempt_start.ROOTS)
        db.execute(
            "INSERT INTO attempt_starts VALUES (?,'worker','codex',?)",
            (worker.attempt, worker.attempt[:8]),
        )
        failed_start.mark(db, worker.attempt, "codex")
        db.execute("UPDATE attempt_readiness SET failure='timed out',session=NULL,delivered=0")
    worker.table = {os.getpid(): worker.table[os.getpid()]}
    monkeypatch.setattr("slimemold.spores.attempt_exit.processes", lambda **_: worker.table)
    assert attempt_retire.retire(tmp_path, worker.attempt, lambda: "lead").state == "exited"

    assert open_attempts(tmp_path) == ()


@pytest.mark.parametrize(
    "damage",
    [
        pytest.param("UPDATE attempt_retirements SET session='other'", id="wrong-session"),
        pytest.param("UPDATE attempt_retirements SET requested_at=0", id="invalid-request-time"),
        pytest.param("UPDATE attempt_retirements SET queued_at=-1", id="invalid-queue-time"),
        pytest.param("UPDATE attempt_retirements SET exited_at=0", id="invalid-time"),
        pytest.param("UPDATE attempt_retirements SET exited_at=1", id="before-launch"),
        pytest.param("UPDATE attempt_readiness SET answered=0", id="starting"),
        pytest.param("DELETE FROM attempt_processes", id="missing-processes"),
    ],
)
def test_inconsistent_retirement_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    worker = Worker(tmp_path, "codex", monkeypatch)
    ready_worker(worker, monkeypatch)
    with dispatch.transaction(tmp_path, initialize=False) as db:
        target = attempt_retire.retirement_target(db, worker.attempt, "lead")
        attempt_retire.request(db, worker.attempt, target, None)
        db.execute("UPDATE attempt_retirements SET exited_at=?", (worker.deadline,))
        db.execute(damage)

    with pytest.raises(Unknown, match="open dispatch attempts"):
        open_attempts(tmp_path)


def test_pending_retirement_in_another_table_cannot_be_hidden_by_an_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = Worker(tmp_path, "codex", monkeypatch)
    ready_worker(worker, monkeypatch)
    with dispatch.transaction(tmp_path, initialize=False) as db:
        target = attempt_retire.retirement_target(db, worker.attempt, "lead")
        attempt_retire.request(db, worker.attempt, target, None)
        db.execute("UPDATE attempt_retirements SET exited_at=?", (worker.deadline,))
        db.execute(retirement_record.SCHEMA.format(table="attempt_pi_retirements"))
        db.execute("INSERT INTO attempt_pi_retirements SELECT * FROM attempt_retirements")
        db.execute("UPDATE attempt_pi_retirements SET exited_at=NULL")

    with pytest.raises(Unknown, match="duplicate retirement"):
        open_attempts(tmp_path)


@pytest.mark.parametrize(
    "damage",
    [
        pytest.param("UPDATE attempt_antigravity_retirements SET session='other'", id="session"),
        pytest.param("UPDATE attempt_origin_starts SET pid=pid+1", id="wrong-process"),
        pytest.param("DELETE FROM attempt_origin_terminals", id="missing-terminal"),
        pytest.param("DELETE FROM attempt_origin_shutdowns", id="missing-shutdown"),
    ],
)
def test_origin_retirement_requires_verified_exit(tmp_path: Path, damage: str) -> None:
    attempt_id = seed(tmp_path, tmp_path / "home", PROCESS.started_at + 60)
    with dispatch.transaction(tmp_path, initialize=False) as db:
        db.execute("UPDATE attempt_origin_starts SET native_session_id=?", (SESSION,))
        start = attempt_origin.stored(db, attempt_id)
        assert start is not None
        receipt = attempt_origin_shutdown.record(db, start, "retire", None)

    assert open_attempts(tmp_path) == (OpenAttempt("receipt", "Synthetic origin", None),)
    with dispatch.transaction(tmp_path, initialize=False) as db:
        db.execute(
            "UPDATE attempt_origin_shutdowns SET exited_at=? WHERE receipt=?",
            (PROCESS.started_at + 1, receipt),
        )
    assert open_attempts(tmp_path) == (OpenAttempt("receipt", "Synthetic origin", None),)
    with dispatch.transaction(tmp_path, initialize=False) as db:
        db.execute(
            "UPDATE attempt_antigravity_retirements SET exited_at=? WHERE receipt=?",
            (PROCESS.started_at + 1, receipt),
        )
    assert open_attempts(tmp_path) == ()
    with dispatch.transaction(tmp_path, initialize=False) as db:
        db.execute(damage)
    with pytest.raises(Unknown, match="open dispatch attempts"):
        open_attempts(tmp_path)


def _seed_opencode(  # noqa: PLR0913
    directory: Path,
    *,
    task: str = "oc-task",
    brief: str = "OpenCode brief",
    failed: bool = False,
    with_server: bool = True,
    with_terminal: bool = True,
    with_witness: bool = True,
    with_retirement: bool = True,
    exited_at: int | None = 1_700_000_010,
    joined: bool = True,
    failure: str | None = "timed out",
    pid_offset: int = 0,
) -> str:
    receipt = dispatch.record_request(
        directory, dispatch.Request("widget", task, "lead", "worker", brief)
    )
    attempt_id = dispatch.begin_attempt(directory, receipt).id
    cwd = directory.resolve()
    sid = f"ses_{attempt_id}" if (not failed or joined) and with_server else None
    tmux_started = 1_700_000_000
    pane_started = 1_700_000_001
    server_started = 1_700_000_002
    with dispatch.transaction(directory, initialize=False) as db:
        db.execute(attempt_opencode.SCHEMA)
        db.execute(
            "INSERT INTO attempt_opencode ("
            "attempt_id,cwd,deadline,challenge,tmux_pid,tmux_started_at,"
            "pane_pid,pane_started_at,pid,started_at,session,message_id,"
            "delivered,answered,failure"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                attempt_id,
                str(cwd),
                1_700_000_300,
                f"c{attempt_id[1:]}",
                100 + pid_offset if with_terminal else None,
                tmux_started if with_terminal else None,
                101 + pid_offset if with_terminal else None,
                pane_started if with_terminal else None,
                102 + pid_offset if with_server else None,
                server_started if with_server else None,
                sid,
                f"bh_{attempt_id[:12]}" if not failed else None,
                0 if failed else 1,
                0 if failed else 1,
                failure if failed else None,
            ),
        )
        if with_terminal and with_witness:
            db.execute(attempt_opencode.TERMINALS_SCHEMA)
            db.execute(
                "INSERT INTO attempt_opencode_terminals ("
                "attempt_id,socket,device,inode,tmux_birth_us,pane_birth_us,"
                "session,pane,name,server_birth_us"
                ") VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    attempt_id,
                    str(cwd / f"opencode-{attempt_id}.tmux"),
                    1,
                    2,
                    tmux_started * 1_000_000 + 123,
                    pane_started * 1_000_000 + 456,
                    b"$1",
                    b"%1",
                    f"spore-{attempt_id}",
                    server_started * 1_000_000 + 789 if with_server else None,
                ),
            )
        if with_retirement:
            start = attempt_opencode.stored(db, attempt_id)
            assert start is not None
            db.execute(attempt_opencode.RETIREMENTS_SCHEMA)
            db.execute(
                "INSERT INTO attempt_opencode_retirements ("
                "attempt_id,receipt,session,failed,launch,requested_at,submission,queued_at,exited_at"
                ") VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    attempt_id,
                    f"b{attempt_id[1:]}",
                    sid,
                    int(failed),
                    attempt_opencode.signature(start),
                    1_700_000_005,
                    "submitted" if exited_at is not None else "pending",
                    1_700_000_006 if exited_at is not None else None,
                    exited_at,
                ),
            )
    return attempt_id


def test_opencode_live_retirement_requires_verified_exit(tmp_path: Path) -> None:
    attempt_id = _seed_opencode(tmp_path, exited_at=None)

    assert open_attempts(tmp_path) == (OpenAttempt("oc-task", "OpenCode brief", None),)
    with dispatch.transaction(tmp_path, initialize=False) as db:
        db.execute(
            "UPDATE attempt_opencode_retirements SET exited_at=? WHERE attempt_id=?",
            (1_700_000_010, attempt_id),
        )
    assert open_attempts(tmp_path) == ()


@pytest.mark.parametrize(
    ("with_server", "joined"),
    [
        pytest.param(True, True, id="with-server-joined"),
        pytest.param(True, False, id="with-server-unjoined"),
        pytest.param(False, False, id="before-server"),
    ],
)
def test_opencode_failed_start_retirement_requires_verified_exit(
    tmp_path: Path, with_server: bool, joined: bool
) -> None:
    attempt_id = _seed_opencode(
        tmp_path, failed=True, with_server=with_server, joined=joined, exited_at=None
    )

    assert open_attempts(tmp_path) == (OpenAttempt("oc-task", "OpenCode brief", None),)
    with dispatch.transaction(tmp_path, initialize=False) as db:
        db.execute(
            "UPDATE attempt_opencode_retirements SET exited_at=? WHERE attempt_id=?",
            (1_700_000_010, attempt_id),
        )
    assert open_attempts(tmp_path) == ()


@pytest.mark.parametrize(
    "damage",
    [
        pytest.param(
            "UPDATE attempt_opencode_retirements SET launch='[[1,1],[2,2],null]'",
            id="wrong-launch-signature",
        ),
        pytest.param("UPDATE attempt_opencode_retirements SET receipt='bad'", id="invalid-receipt"),
        pytest.param(
            "UPDATE attempt_opencode_retirements SET requested_at=0", id="invalid-request-time"
        ),
        pytest.param(
            "UPDATE attempt_opencode_retirements SET queued_at=-1", id="invalid-queue-time"
        ),
        pytest.param("UPDATE attempt_opencode_retirements SET exited_at=0", id="invalid-exit-time"),
        pytest.param(
            "UPDATE attempt_opencode_retirements SET exited_at=1700000001", id="before-server-start"
        ),
        pytest.param("UPDATE attempt_opencode SET answered=0", id="not-ready"),
        pytest.param("UPDATE attempt_opencode SET failure='timed out'", id="failed-flag-mismatch"),
        pytest.param("UPDATE attempt_opencode SET delivered=0", id="undelivered"),
        pytest.param("DELETE FROM attempt_opencode_terminals", id="missing-witness-row"),
        pytest.param("DROP TABLE attempt_opencode_terminals", id="missing-witness-table"),
        pytest.param(
            "UPDATE attempt_opencode_terminals SET name='spore-other'", id="wrong-witness-name"
        ),
        pytest.param(
            "UPDATE attempt_opencode_terminals SET tmux_birth_us=1700000099000000",
            id="wrong-tmux-birth",
        ),
        pytest.param(
            "UPDATE attempt_opencode_terminals SET pane_birth_us=1700000099000000",
            id="wrong-pane-birth",
        ),
        pytest.param(
            "UPDATE attempt_opencode_terminals SET server_birth_us=1700000099000000",
            id="wrong-server-birth",
        ),
        pytest.param(
            "UPDATE attempt_opencode_terminals SET server_birth_us=NULL", id="missing-server-birth"
        ),
    ],
)
def test_inconsistent_opencode_live_retirement_is_unknown(tmp_path: Path, damage: str) -> None:
    _seed_opencode(tmp_path)
    with dispatch.transaction(tmp_path, initialize=False) as db:
        db.execute(damage)

    with pytest.raises(Unknown, match="open dispatch attempts"):
        open_attempts(tmp_path)


@pytest.mark.parametrize(
    "damage",
    [
        pytest.param("UPDATE attempt_opencode_retirements SET session='other'", id="wrong-session"),
        pytest.param(
            "UPDATE attempt_opencode_retirements SET session=NULL", id="missing-joined-session"
        ),
        pytest.param(
            "UPDATE attempt_opencode_retirements SET launch='[[1,1],[2,2],null]'",
            id="wrong-launch-signature",
        ),
        pytest.param(
            "UPDATE attempt_opencode_retirements SET exited_at=1700000001", id="before-server-start"
        ),
        pytest.param("UPDATE attempt_opencode SET failure='   '", id="blank-failure"),
        pytest.param("DELETE FROM attempt_opencode_terminals", id="missing-witness-row"),
    ],
)
def test_inconsistent_opencode_failed_retirement_is_unknown(tmp_path: Path, damage: str) -> None:
    _seed_opencode(tmp_path, failed=True, with_server=True, joined=True)
    with dispatch.transaction(tmp_path, initialize=False) as db:
        db.execute(damage)

    with pytest.raises(Unknown, match="open dispatch attempts"):
        open_attempts(tmp_path)


def test_opencode_failed_flag_on_live_attempt_is_unknown(tmp_path: Path) -> None:
    attempt_id = _seed_opencode(tmp_path)
    with dispatch.transaction(tmp_path, initialize=False) as db:
        db.execute(
            "UPDATE attempt_opencode_retirements SET failed=1 WHERE attempt_id=?", (attempt_id,)
        )

    with pytest.raises(Unknown, match="open dispatch attempts"):
        open_attempts(tmp_path)


def test_opencode_unexpected_server_birth_is_unknown(tmp_path: Path) -> None:
    _seed_opencode(tmp_path, failed=True, with_server=False, joined=False)
    with dispatch.transaction(tmp_path, initialize=False) as db:
        db.execute("UPDATE attempt_opencode_terminals SET server_birth_us=1700000002000000")

    with pytest.raises(Unknown, match="open dispatch attempts"):
        open_attempts(tmp_path)


def test_opencode_pre_tmux_failed_start_retirement_keeps_its_veto(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    receipt = dispatch.record_request(
        tmp_path, dispatch.Request("widget", "pre-tmux", "lead", "worker", "Pre-tmux brief")
    )
    attempt_id = dispatch.begin_attempt(tmp_path, receipt).id
    role = tmp_path / f"spore-{attempt_id}.md"
    role.write_text("worker")
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("allowed", "fixture"),
    )
    monkeypatch.setattr(
        "slimemold.spores.opencode_control.processes",
        lambda: {os.getpid(): Process(1, datetime(2027, 1, 1, tzinfo=UTC), "python")},
    )
    attempt_start.advance_startup(
        tmp_path,
        receipt,
        lambda _req, _att: attempt_start.FleetLauncher(
            {"worker": Engine("opencode", "provider/model", "none")},
            role,
            tmp_path.resolve(),
            lambda _a: (_ for _ in ()).throw(OSError("tmux failed")),
            opencode_cwd=tmp_path.resolve(),
        ),
        lambda _args: pytest.fail("unexpected service call"),
        deadline=int(time.time()) + 300,
        lead="lead",
        origin_call=lambda *_: pytest.fail("unexpected origin"),
    )
    retired = attempt_retire.retire(tmp_path, attempt_id, lambda: "lead", env={})
    assert retired.state == "exited"
    _seed_opencode(tmp_path, task="sibling-open", brief="Open brief", with_retirement=False)
    _seed_opencode(tmp_path, task="sibling-retired", brief="Retired brief", pid_offset=10)

    assert set(open_attempts(tmp_path)) == {
        OpenAttempt("pre-tmux", "Pre-tmux brief", None),
        OpenAttempt("sibling-open", "Open brief", None),
    }


def test_opencode_pre_tmux_failed_retirement_with_unexpected_witness_is_unknown(
    tmp_path: Path,
) -> None:
    attempt_id = _seed_opencode(tmp_path, failed=True, with_server=False, with_terminal=False)
    with dispatch.transaction(tmp_path, initialize=False) as db:
        db.execute(attempt_opencode.TERMINALS_SCHEMA)
        db.execute(
            "INSERT INTO attempt_opencode_terminals ("
            "attempt_id,socket,device,inode,tmux_birth_us,pane_birth_us,"
            "session,pane,name,server_birth_us"
            ") VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                attempt_id,
                str(tmp_path.resolve() / f"opencode-{attempt_id}.tmux"),
                1,
                2,
                1_700_000_000_123_456,
                1_700_000_001_123_456,
                b"$1",
                b"%1",
                f"spore-{attempt_id}",
                None,
            ),
        )

    with pytest.raises(Unknown, match="open dispatch attempts"):
        open_attempts(tmp_path)


def test_opencode_pre_tmux_failed_retirement_with_finish_is_unknown(tmp_path: Path) -> None:
    attempt_id = _seed_opencode(tmp_path, failed=True, with_server=False, with_terminal=False)
    with dispatch.transaction(tmp_path, initialize=False) as db:
        db.execute(attempt_opencode.FINISHES_SCHEMA)
        db.execute(
            "INSERT INTO attempt_opencode_finishes (attempt_id,receipt,report) VALUES (?,?,?)",
            (attempt_id, "f" * 32, "{}"),
        )

    with pytest.raises(Unknown, match="open dispatch attempts"):
        open_attempts(tmp_path)


@pytest.mark.parametrize(
    "shutdown_exit",
    [
        pytest.param("absent", id="no-shutdown"),
        pytest.param(None, id="pending-shutdown"),
        pytest.param(1_700_000_011, id="later-shutdown"),
    ],
)
def test_opencode_retirement_with_same_attempt_finish_is_unknown(
    tmp_path: Path, shutdown_exit: int | str | None
) -> None:
    attempt_id = _seed_opencode(tmp_path)
    finish_receipt = "f" * 32
    with dispatch.transaction(tmp_path, initialize=False) as db:
        db.execute(attempt_opencode.FINISHES_SCHEMA)
        db.execute(
            "INSERT INTO attempt_opencode_finishes (attempt_id,receipt,report) VALUES (?,?,?)",
            (attempt_id, finish_receipt, "{}"),
        )
        if shutdown_exit != "absent":
            db.execute(attempt_opencode.SHUTDOWNS_SCHEMA)
            db.execute(
                "INSERT INTO attempt_opencode_shutdowns "
                "(finish_receipt,requested_at,submission,exited_at) VALUES (?,?,?,?)",
                (finish_receipt, 1_700_000_006, "submitted", shutdown_exit),
            )

    with pytest.raises(Unknown, match="open dispatch attempts"):
        open_attempts(tmp_path)


def test_opencode_sibling_finish_does_not_block_retired_attempt(tmp_path: Path) -> None:
    _seed_opencode(tmp_path, task="retired", brief="Retired brief")
    sibling_id = _seed_opencode(
        tmp_path, task="finished", brief="Finished brief", with_retirement=False, pid_offset=10
    )
    finish_receipt = "f" * 32
    with dispatch.transaction(tmp_path, initialize=False) as db:
        db.execute(attempt_opencode.FINISHES_SCHEMA)
        db.execute(
            "INSERT INTO attempt_opencode_finishes (attempt_id,receipt,report) VALUES (?,?,?)",
            (sibling_id, finish_receipt, "{}"),
        )
        db.execute(attempt_opencode.SHUTDOWNS_SCHEMA)
        db.execute(
            "INSERT INTO attempt_opencode_shutdowns "
            "(finish_receipt,requested_at,submission,exited_at) VALUES (?,?,?,?)",
            (finish_receipt, 1_700_000_006, "submitted", 1_700_000_011),
        )

    assert open_attempts(tmp_path) == (OpenAttempt("finished", "Finished brief", None),)


def test_opencode_retirement_conflicting_attempt_starts_is_unknown(tmp_path: Path) -> None:
    attempt_id = _seed_opencode(tmp_path)
    with dispatch.transaction(tmp_path, initialize=False) as db:
        db.execute(attempt_start.STARTS)
        db.execute(attempt_start.ROOTS)
        db.execute(
            "INSERT INTO attempt_starts VALUES (?,?,?,?)",
            (attempt_id, f"spore-{attempt_id}", "codex", attempt_id[:8]),
        )

    with pytest.raises(Unknown, match="open dispatch attempts"):
        open_attempts(tmp_path)


@pytest.mark.parametrize(
    ("other_table", "exited_at"),
    [
        pytest.param("attempt_retirements", 1_700_000_010, id="codex-table-with-exit"),
        pytest.param("attempt_unpinned_retirements", None, id="unpinned-table-with-pending-oc"),
        pytest.param("attempt_unpinned_retirements", 1_700_000_010, id="unpinned-table-with-exit"),
    ],
)
def test_duplicate_opencode_retirement_across_tables_is_unknown(
    tmp_path: Path, other_table: str, exited_at: int | None
) -> None:
    attempt_id = _seed_opencode(tmp_path, exited_at=exited_at)
    with dispatch.transaction(tmp_path, initialize=False) as db:
        db.execute(
            "CREATE TABLE attempt_readiness ("
            "attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id)"
            ") STRICT"
        )
        db.execute("INSERT INTO attempt_readiness VALUES (?)", (attempt_id,))
        if other_table == "attempt_unpinned_retirements":
            db.execute(failed_start.UNPINNED_SCHEMA)
            db.execute(
                "INSERT INTO attempt_unpinned_retirements "
                "(attempt_id,receipt,harness,processes,requested_at,exited_at) "
                "VALUES (?,?,?,?,?,?)",
                (attempt_id, "d" * 32, "codex", "[]", 1_700_000_005, 1_700_000_010),
            )
        else:
            db.execute(retirement_record.SCHEMA.format(table=other_table))
            db.execute(
                f"INSERT INTO {other_table} "  # noqa: S608
                "(attempt_id,receipt,session,requested_at,queued_at,exited_at) "
                "VALUES (?,?,?,?,?,?)",
                (attempt_id, "d" * 32, "s", 1_700_000_005, None, None),
            )

    with pytest.raises(Unknown, match="duplicate retirement"):
        open_attempts(tmp_path)


def test_store_without_opencode_retirement_or_terminal_tables_keeps_attempt_open(
    tmp_path: Path,
) -> None:
    _seed_opencode(tmp_path, with_witness=False, with_retirement=False)

    assert open_attempts(tmp_path) == (OpenAttempt("oc-task", "OpenCode brief", None),)


def test_missing_dispatch_store_has_no_open_attempts(tmp_path: Path) -> None:
    assert open_attempts(tmp_path) == ()


def test_unreadable_dispatch_store_is_unknown(tmp_path: Path) -> None:
    with closing(sqlite3.connect(tmp_path / dispatch.NAME)) as db:
        db.execute("PRAGMA user_version = 9")
    (tmp_path / dispatch.NAME).chmod(0o600)

    with pytest.raises(Unknown, match="dispatch"):
        open_attempts(tmp_path)


def test_every_hop_of_a_link_on_path_counts(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    for name in ("bin", "tree", "store"):
        (root / name).mkdir()
    (root / "store/tool").write_text("x")
    (root / "tree/tool").symlink_to("../store/tool")
    (root / "bin/tool").symlink_to("../tree/tool")

    found = path_links(f"{root / 'bin'}:relative:{root / 'absent'}")

    assert {str(root / "bin"), str(root / "tree/tool"), str(root / "store/tool")} <= set(found)


@pytest.mark.parametrize(
    ("use", "expected"),
    [
        pytest.param(NOTHING, None, id="free"),
        pytest.param(replace(NOTHING, open_paths={f"{PATH}0/a": "vim"}), None, id="sibling"),
        pytest.param(
            replace(NOTHING, open_paths={str(PATH).upper(): "vim"}), "open_files", id="letter-case"
        ),
        pytest.param(replace(NOTHING, session_paths=(f"{PATH}/a",)), "live_session", id="session"),
        pytest.param(replace(NOTHING, path_links=(f"{PATH}/bin/x",)), "on_path", id="on-path"),
        pytest.param(attempt(task="task-1-fix"), "open_dispatch_attempt", id="longer-task-name"),
        pytest.param(attempt(task="widget"), "open_dispatch_attempt", id="folder-around"),
        pytest.param(attempt(task="work"), None, id="root"),
        pytest.param(
            attempt(brief="in ~/work/widget/task-1."), "open_dispatch_attempt", id="in-brief"
        ),
        pytest.param(attempt(brief="in ~/work/widget/task-12"), None, id="other-folder-in-brief"),
        pytest.param(attempt(checkout=f"{PATH}/a"), "open_dispatch_attempt", id="checkout-inside"),
        pytest.param(
            attempt(checkout=str(PATH.parent)), "open_dispatch_attempt", id="checkout-around"
        ),
    ],
)
def test_reason_names_what_uses_a_folder(use: InUse, expected: str | None) -> None:
    found = reason(use, Place(PATH, HOME, HOME / "work"))

    assert (found[0] if found is not None else None) == expected


def test_session_around_build_output_uses_it() -> None:
    use = replace(NOTHING, session_paths=(str(PATH.parent),))

    assert reason(use, Place(PATH, HOME, HOME / "work", part_of_folder=True)) is not None
    assert reason(use, Place(PATH, HOME, HOME / "work")) is None


@pytest.mark.parametrize(
    "folder",
    [
        pytest.param(PATH / "crate", id="beside"),
        pytest.param(Path(str(PATH.parent).upper()), id="further-out-in-other-letter-case"),
    ],
)
def test_session_in_a_folder_around_build_output_uses_it(folder: Path) -> None:
    use = replace(NOTHING, session_paths=(str(folder),))
    place = Place(PATH / "target", HOME, HOME / "work", part_of_folder=True)

    assert reason(use, place) == ("live_session", None)


def test_running_side_session_is_a_live_launch(tmp_path: Path) -> None:
    clock = tmp_path / "clock"
    clock.mkdir(mode=0o700)
    pin = Generation(41, 100)
    record = AttachedRecord(
        "a" * 32, "side", "lead", "lead-side", "claude", "s", None, 100, None, pin, None
    )
    path = write_record(clock, record)

    assert launch_generations(clock) == {pin}

    path.write_text("{")
    with pytest.raises(Unknown):
        launch_generations(clock)


def test_unreadable_process_list_is_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken() -> dict[int, Process]:
        raise ValueError("unexpected line")

    monkeypatch.setattr(cleanup_use, "processes", broken)

    with pytest.raises(Unknown, match="unexpected line"):
        cleanup_use.look((tmp_path,), {}, reporter(), "", ())


def test_path_that_lsof_would_escape_is_unsupported() -> None:
    assert reason(NOTHING, Place(HOME / "wörk", HOME)) == ("unsupported_path", None)
