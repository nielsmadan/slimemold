import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest

from fixtures.dispatch_fixture import Worker, finish_worker, ready_worker, request_shutdown
from slimemold.runtime.bindings import binding_store
from slimemold.scheduler.clock_io import JSON
from slimemold.spores import attempt_shutdown
from slimemold.spores.dispatch import transaction


def fake_hooklinesinker(root: Path, output: str) -> Path:
    tools = root / "tools"
    tools.mkdir(exist_ok=True)
    (tools / "report").write_text(output)
    command = tools / "hooklinesinker"
    command.write_text('#!/bin/sh\ntest "$*" = "sessions --json" && cat "${0%/*}/report"\n')
    command.chmod(0o700)
    return tools


def session_report(*sessions: JSON, problems: tuple[JSON, ...] = ()) -> str:
    return json.dumps({"protocol": 1, "sessions": sessions, "problems": problems})


SPORE_RUNNER = """
import json, os, sys
from datetime import datetime
from slimemold.spores import attempt_exit, attempt_retire
from slimemold import cli
from slimemold.commands import common
from slimemold.runtime.self_exit import Process

parent = int(sys.argv[1])
table = {pid: Process(ppid, datetime.fromisoformat(start), exe)
         for pid, ppid, start, exe in json.load(sys.stdin)}
table[os.getpid()] = Process(parent, table[parent].start, 'slimemold')
common.processes = lambda: table
attempt_exit.processes = lambda *, timeout=3: table
attempt_retire.remaining_processes = lambda launch: [
    p for p in launch.processes if p.pid in table
]
raise SystemExit(cli.main(sys.argv[2:]))
"""


def setup_bindings(state_home: Path, started_at: str, lead: str = "lead", pid: int = 50) -> None:
    db_path = binding_store({"XDG_STATE_HOME": str(state_home)})
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.executescript(
            "CREATE TABLE IF NOT EXISTS meta(key,value);"
            "DELETE FROM meta WHERE key='schema_version';"
            "INSERT INTO meta VALUES('schema_version','3');"
            "CREATE TABLE IF NOT EXISTS bindings(agent,harness,state,session_id,app_server_pid,"
            "app_server_socket,tmux_target,pid,process_started_at);"
            "DELETE FROM bindings;"
        )
        db.execute(
            "INSERT INTO bindings VALUES (?, 'claude', 'live', ?, NULL, NULL, NULL, ?, ?)",
            (lead, f"{lead}-{pid}", pid, started_at),
        )
    db_path.chmod(0o600)


def invoke_spore(
    worker: Worker,
    state_home: Path,
    *args: str,
    tools: Path | None = None,
    lead: str = "lead",
) -> subprocess.CompletedProcess[str]:
    setup_bindings(state_home, worker.table[1].start.isoformat(), lead=lead, pid=50)
    worker.table[50] = worker.table[1]
    snapshot = [
        [pid, proc.parent, proc.start.isoformat(), proc.executable]
        for pid, proc in worker.table.items()
    ]
    path = f"{tools}:{os.environ['PATH']}" if tools is not None else "/usr/bin:/bin"
    env = {"PATH": path, "XDG_STATE_HOME": str(state_home)}
    return subprocess.run(
        [sys.executable, "-c", SPORE_RUNNER, "50", "spore", *args],
        input=json.dumps(snapshot),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


WORKING = "HooklineSinker reports the worker's turn is still running"
SUBAGENTS = "HooklineSinker reports the worker has subagents running"
CLAUDE_IDLE = (
    "HooklineSinker reports the worker is idle; its host closes it after Claude's idle "
    "notice, about 60 seconds after the last turn ended, and not while background tasks "
    "or scheduled wakeups are left"
)
PI_IDLE = (
    "HooklineSinker reports the worker is idle and its adapter has not taken the request yet; "
    "retry the same command"
)
NO_RECORD = (
    "HooklineSinker has no record of the worker's session, "
    "and the worker's host cannot close without one"
)
PROBLEMS = (
    "HooklineSinker's session report has problems, "
    "and the worker's host cannot close until it is clean"
)
UNREADABLE = (
    "HooklineSinker's session report cannot be read, and the worker's host cannot close without it"
)


CASES: dict[str, tuple[str, Callable[[JSON], str], str | None]] = {
    "claude-working": (
        "claude",
        lambda row: session_report({**row, "phase": "working", "activity": {"subagents": 0}}),
        WORKING,
    ),
    "pi-working": (
        "pi",
        lambda row: session_report({**row, "phase": "working", "activity": {"subagents": 0}}),
        WORKING,
    ),
    "claude-subagents": (
        "claude",
        lambda row: session_report({**row, "phase": "idle", "activity": {"subagents": 2}}),
        SUBAGENTS,
    ),
    "pi-subagents": (
        "pi",
        lambda row: session_report({**row, "phase": "idle", "activity": {"subagents": 1}}),
        SUBAGENTS,
    ),
    "claude-idle": (
        "claude",
        lambda row: session_report({**row, "phase": "idle", "activity": {"subagents": 0}}),
        CLAUDE_IDLE,
    ),
    "pi-idle": (
        "pi",
        lambda row: session_report({**row, "phase": "idle", "activity": {"subagents": 0}}),
        PI_IDLE,
    ),
    "claude-no-record": ("claude", lambda row: session_report(), NO_RECORD),
    "pi-no-record": ("pi", lambda row: session_report(), None),
    "claude-problems": (
        "claude",
        lambda row: session_report(row, problems=({"message": "bad"},)),
        PROBLEMS,
    ),
    "pi-problems": (
        "pi",
        lambda row: session_report(row, problems=({"message": "bad"},)),
        None,
    ),
    "claude-unreadable": ("claude", lambda row: "not json", UNREADABLE),
    "pi-unreadable": ("pi", lambda row: "not json", None),
}


@pytest.mark.parametrize("command", ["close", "retire"])
@pytest.mark.parametrize("case_name", CASES)
def test_requested_claude_and_pi_say_what_report_shows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, case_name: str
) -> None:
    harness, make_report, expected = CASES[case_name]
    directory = tmp_path / "slimemold/clock"
    worker = Worker(directory, harness, monkeypatch)
    receipt = finish_worker(worker, monkeypatch) if command == "close" else None
    if command == "retire":
        ready_worker(worker, monkeypatch)
    target = receipt if receipt is not None else worker.attempt
    tools = fake_hooklinesinker(tmp_path, make_report(worker.report))
    reply = invoke_spore(worker, tmp_path, command, target, tools=tools)
    assert reply.returncode == 0, reply.stderr
    body = json.loads(reply.stdout)
    assert body["state"] == "requested"
    if command == "close":
        assert list(body) == ["receipt", "state"]
        assert body == {"receipt": receipt, "state": "requested"}
        assert reply.stderr == (f"slimemold spore close: {expected}\n" if expected else "")
    else:
        assert list(body) == ["attempt", "receipt", "state", "queued"]
        assert body["attempt"] == worker.attempt
        assert body["queued"] is False
        lines = [line for line in reply.stderr.splitlines() if "HooklineSinker" in line]
        assert lines == ([f"slimemold spore retire: {expected}"] if expected else [])


@pytest.mark.parametrize("command", ["close", "retire"])
@pytest.mark.parametrize(
    "patch_row",
    [
        {"phase": None, "activity": {"subagents": 0}},
        {"phase": "unknown", "activity": {"subagents": 0}},
        {"phase": "idle"},
        {"phase": "idle", "activity": None},
        {"phase": "idle", "activity": {"subagents": True}},
        {"phase": "idle", "activity": {"subagents": -1}},
        {"phase": "idle", "activity": {"subagents": "0"}},
    ],
)
def test_odd_or_missing_phase_or_subagents_says_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    patch_row: JSON,
) -> None:
    directory = tmp_path / "slimemold/clock"
    worker = Worker(directory, "claude", monkeypatch)
    receipt = finish_worker(worker, monkeypatch) if command == "close" else None
    if command == "retire":
        ready_worker(worker, monkeypatch)
    target = receipt if receipt is not None else worker.attempt
    tools = fake_hooklinesinker(tmp_path, session_report({**worker.report, **patch_row}))
    reply = invoke_spore(worker, tmp_path, command, target, tools=tools)
    assert reply.returncode == 0, reply.stderr
    assert json.loads(reply.stdout)["state"] == "requested"
    lines = [line for line in reply.stderr.splitlines() if "HooklineSinker" in line]
    assert lines == []


@pytest.mark.parametrize("state", ["accepted", "exited"])
def test_accepted_and_exited_print_no_close_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    directory = tmp_path / "slimemold/clock"
    worker = Worker(directory, "claude", monkeypatch)
    receipt = finish_worker(worker, monkeypatch)
    assert request_shutdown(directory, receipt) == "requested"
    if state == "accepted":
        with transaction(directory, initialize=False) as db:
            attempt_shutdown.mark_accepted(db, receipt)
    else:
        worker.table.pop(worker.native)
        worker.table.pop(worker.native - 1)
    tools = fake_hooklinesinker(tmp_path, session_report())
    reply = invoke_spore(worker, tmp_path, "close", receipt, tools=tools)
    assert reply.returncode == 0, reply.stderr
    assert json.loads(reply.stdout) == {"receipt": receipt, "state": state}
    assert reply.stderr == ""


@pytest.mark.parametrize("harness", ["codex", "pi", "claude"])
def test_retire_on_finished_attempt_names_receipt_only_for_lead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    directory = tmp_path / "slimemold/clock"
    worker = Worker(directory, harness, monkeypatch)
    receipt = finish_worker(worker, monkeypatch)

    other = invoke_spore(worker, tmp_path, "retire", worker.attempt, lead="other")
    assert other.returncode == 1
    assert "only the dispatching lead can retire this attempt" in other.stderr
    assert receipt not in other.stderr

    lead = invoke_spore(worker, tmp_path, "retire", worker.attempt, lead="lead")
    assert lead.returncode == 1
    assert (
        f"attempt already finished; use spore close with its finish receipt {receipt}"
        in lead.stderr
    )


def test_close_gap_returns_none_for_unknown_reference(tmp_path: Path) -> None:
    assert attempt_shutdown.close_gap(tmp_path, uuid4().hex, {}) is None


CLAUDE_WAIT_CASES: list[tuple[JSON, str]] = [
    (
        {"subagents": 0, "backgroundTasks": 1, "backgroundTaskIds": ["bgspfa35n"]},
        "HooklineSinker reports the worker is idle; its host waits for 1 background task: bgspfa35n",
    ),
    (
        {"subagents": 0, "scheduledWakeups": 1, "scheduledWakeupIds": ["cron-001"]},
        "HooklineSinker reports the worker is idle; its host waits for 1 scheduled wakeup: cron-001",
    ),
    (
        {
            "subagents": 0,
            "backgroundTasks": 2,
            "scheduledWakeups": 1,
            "backgroundTaskIds": ["bg1", "bg2"],
            "scheduledWakeupIds": ["cron-1"],
        },
        (
            "HooklineSinker reports the worker is idle; its host waits for 2 background tasks and "
            "1 scheduled wakeup: bg1, bg2, cron-1"
        ),
    ),
    (
        {"subagents": 0, "backgroundTasks": 2, "backgroundTaskIds": ["bg1"]},
        "HooklineSinker reports the worker is idle; its host waits for 2 background tasks: bg1",
    ),
    (
        {"subagents": 0, "backgroundTasks": 2},
        "HooklineSinker reports the worker is idle; its host waits for 2 background tasks",
    ),
    (
        {
            "subagents": 0,
            "backgroundTasks": 2,
            "backgroundTaskIds": ["bgspfa35n", "bad id with spaces", "secret\ncmd"],
        },
        "HooklineSinker reports the worker is idle; its host waits for 2 background tasks: bgspfa35n",
    ),
    (
        {
            "subagents": 0,
            "backgroundTasks": 8,
            "scheduledWakeups": 5,
            "backgroundTaskIds": [f"bg{i}" for i in range(8)],
            "scheduledWakeupIds": [f"cr{i}" for i in range(5)],
        },
        (
            "HooklineSinker reports the worker is idle; its host waits for 8 background tasks and "
            "5 scheduled wakeups: bg0, bg1, bg2, bg3, bg4, bg5, bg6, bg7, cr0, cr1"
        ),
    ),
]


@pytest.mark.parametrize("command", ["close", "retire"])
@pytest.mark.parametrize("case", CLAUDE_WAIT_CASES)
def test_claude_close_and_retire_name_reported_wait(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    case: tuple[JSON, str],
) -> None:
    activity, expected = case
    directory = tmp_path / "slimemold/clock"
    worker = Worker(directory, "claude", monkeypatch)
    receipt = finish_worker(worker, monkeypatch) if command == "close" else None
    if command == "retire":
        ready_worker(worker, monkeypatch)
    target = receipt if receipt is not None else worker.attempt
    tools = fake_hooklinesinker(
        tmp_path,
        session_report({**worker.report, "phase": "idle", "activity": activity}),
    )
    reply = invoke_spore(worker, tmp_path, command, target, tools=tools)
    assert reply.returncode == 0, reply.stderr
    assert json.loads(reply.stdout)["state"] == "requested"
    if command == "close":
        assert reply.stderr == f"slimemold spore close: {expected}\n"
    else:
        lines = [line for line in reply.stderr.splitlines() if "HooklineSinker" in line]
        assert lines == [f"slimemold spore retire: {expected}"]


@pytest.mark.parametrize("command", ["close", "retire"])
@pytest.mark.parametrize(
    "activity",
    [
        {"subagents": 0},
        {"subagents": 0, "backgroundTasks": 0, "scheduledWakeups": 0},
        {"subagents": 0, "backgroundTasks": True},
        {"subagents": 0, "scheduledWakeups": False},
        {"subagents": 0, "backgroundTasks": -1},
        {"subagents": 0, "scheduledWakeups": -2},
        {"subagents": 0, "backgroundTasks": "1"},
        {"subagents": 0, "backgroundTasks": 1, "backgroundTaskIds": "bg1"},
        {"subagents": 0, "backgroundTasks": 1, "backgroundTaskIds": [123]},
        {"subagents": 0, "scheduledWakeups": 1, "scheduledWakeupIds": {"id": "c1"}},
        {"subagents": 0, "scheduledWakeups": 1, "scheduledWakeupIds": None},
    ],
)
def test_absent_zero_or_odd_claude_wait_fields_keep_general_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    activity: JSON,
) -> None:
    directory = tmp_path / "slimemold/clock"
    worker = Worker(directory, "claude", monkeypatch)
    receipt = finish_worker(worker, monkeypatch) if command == "close" else None
    if command == "retire":
        ready_worker(worker, monkeypatch)
    target = receipt if receipt is not None else worker.attempt
    tools = fake_hooklinesinker(
        tmp_path,
        session_report({**worker.report, "phase": "idle", "activity": activity}),
    )
    reply = invoke_spore(worker, tmp_path, command, target, tools=tools)
    assert reply.returncode == 0, reply.stderr
    assert json.loads(reply.stdout)["state"] == "requested"
    if command == "close":
        assert reply.stderr == f"slimemold spore close: {CLAUDE_IDLE}\n"
    else:
        lines = [line for line in reply.stderr.splitlines() if "HooklineSinker" in line]
        assert lines == [f"slimemold spore retire: {CLAUDE_IDLE}"]


@pytest.mark.parametrize(
    ("patch_row", "expected"),
    [
        (
            {
                "phase": "working",
                "activity": {
                    "subagents": 0,
                    "backgroundTasks": 1,
                    "backgroundTaskIds": ["bgspfa35n"],
                },
            },
            WORKING,
        ),
        (
            {
                "phase": "idle",
                "activity": {
                    "subagents": 1,
                    "backgroundTasks": 1,
                    "backgroundTaskIds": ["bgspfa35n"],
                },
            },
            SUBAGENTS,
        ),
    ],
)
def test_claude_wait_does_not_mask_working_or_subagents(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    patch_row: JSON,
    expected: str,
) -> None:
    directory = tmp_path / "slimemold/clock"
    worker = Worker(directory, "claude", monkeypatch)
    receipt = finish_worker(worker, monkeypatch)
    tools = fake_hooklinesinker(tmp_path, session_report({**worker.report, **patch_row}))
    reply = invoke_spore(worker, tmp_path, "close", receipt, tools=tools)
    assert reply.returncode == 0, reply.stderr
    assert reply.stderr == f"slimemold spore close: {expected}\n"
