import os
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from fixtures.cleanup_fixture import NOTHING
from fixtures.dispatch_fixture import Worker, ready_worker
from fixtures.origin_seed import PROCESS, SESSION, seed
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
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process
from slimemold.sessions.attached_records import AttachedRecord, write_record
from slimemold.spores import (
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
