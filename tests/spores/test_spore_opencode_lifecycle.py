import json
import os
import sqlite3
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from fixtures.dispatch_fixture import Worker
from slimemold import cli
from slimemold.commands import common
from slimemold.commands import spores as spores_cli
from slimemold.config import service_policy
from slimemold.reviews.poll import parse_settings
from slimemold.runtime.bounded_run import Deadline
from slimemold.runtime.layout import Engine
from slimemold.runtime.leftover_sessions import FINISH_GRACE, Generation, classify
from slimemold.runtime.self_exit import Process
from slimemold.scheduler.clock_io import JSON
from slimemold.sessions import recorded_sessions
from slimemold.spores import (
    accept_merges,
    attempt_accept,
    attempt_drop,
    attempt_exit,
    attempt_finish,
    attempt_opencode,
    attempt_pulls,
    attempt_readiness,
    attempt_retire,
    attempt_shutdown,
    attempt_snapshot,
    attempt_start,
    opencode_control,
    origin_terminal,
    retirement_record,
    spore_list,
)
from slimemold.spores.dispatch import Request, begin_attempt, record_request, transaction
from slimemold.spores.origin_control import Refused
from slimemold.spores.origin_terminal import Identity

STAMP = datetime(2027, 1, 1, tzinfo=UTC)
STAMP_SEC = int(STAMP.timestamp())
STAMP_US = STAMP_SEC * 1_000_000
OK = {"schema_version": 1, "status": "ok", "warnings": []}
PR_URL = "https://github.com/owner/widgets/pull/12"
MERGE_SHA = "a" * 40
POLL_SETTINGS = parse_settings(
    {
        "dev": "dev-bot",
        "maintainer": "maint",
        "alerts_room": "alerts",
        "repo": {"owner/widgets": {"lead": "lead", "review": "author"}},
    }
)
IDLE_SCREEN = (
    "\n"
    "  \x1b[38;2;92;156;245m┃\x1b[0m   \n"
    "  \x1b[38;2;92;156;245m┃\x1b[0m   \n"
    "  \x1b[38;2;92;156;245m┃\x1b[0m  Build · M Stub\n"
    "  \x1b[38;2;92;156;245m╹▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀\x1b[0m\n"
    "  /tmp/work    2 (0%)  ctrl+p commands\n"
).encode()
IDLE_CURSOR = b"5|2|1\n"


class OpenCodeWorker:
    def __init__(  # noqa: PLR0913
        self,
        directory: Path,
        patch: pytest.MonkeyPatch,
        *,
        task: str = "open",
        base_pid: int = 10,
        injector: bool = True,
        with_witness: bool = True,
        table: dict[int, Process] | None = None,
        birth_map: dict[int, int] | None = None,
    ) -> None:
        self.directory = directory.resolve()
        self.patch = patch
        self.deadline = int(time.time()) + 300
        self.request = Request("widgets", task, "lead", "worker", f"Task {task}")
        self.receipt = record_request(self.directory, self.request)
        self.attempt = begin_attempt(self.directory, self.receipt).id
        self.handle = f"spore-{self.attempt}"
        self.sid = f"ses_{self.attempt}"
        self.role = self.directory / f"{self.handle}.md"
        self.role.write_text("Worker role.")
        self.tmux_pid = base_pid
        self.pane_pid = base_pid + 1
        self.wrapper_pid = base_pid + 2 if injector else self.pane_pid
        self.server_pid = base_pid + 3
        self.injector = injector
        self.with_witness = with_witness
        self.sock = self.directory / f"opencode-{self.attempt}.tmux"
        self.source = (1, 1000 + base_pid)
        self.table = (
            table
            if table is not None
            else {
                1: Process(0, STAMP, "/init"),
                os.getpid(): Process(self.server_pid, STAMP, "slimemold"),
            }
        )
        self.table[self.tmux_pid] = Process(1, STAMP, "tmux")
        if injector:
            self.table[self.pane_pid] = Process(self.tmux_pid, STAMP, "/bin/sh")
            self.table[self.wrapper_pid] = Process(self.pane_pid, STAMP, "/bin/opencode")
        else:
            self.table[self.pane_pid] = Process(self.tmux_pid, STAMP, "/bin/opencode")
        self.table[self.server_pid] = Process(self.wrapper_pid, STAMP, "/bin/opencode")
        self.birth_map = birth_map if birth_map is not None else {}
        for pid in (self.tmux_pid, self.pane_pid, self.wrapper_pid, self.server_pid):
            self.birth_map[pid] = STAMP_US
        self.root: JSON = {
            "protocol": 1,
            "agent": "opencode",
            "running": True,
            "remoteHost": None,
            "phase": "idle",
            "activity": {"subagents": 0},
            "session": {"id": self.sid, "cwd": str(self.directory)},
            "process": {"pid": self.server_pid, "startedAt": STAMP.isoformat()},
        }
        self.route: JSON = {
            "harness": "opencode",
            "agent": None,
            "session_id": self.sid,
            "reachable": True,
            "route": "opencode-plugin",
            "cwd": str(self.directory),
        }
        self.people: list[JSON] = []
        self.sent: dict[str, str] = {}
        self.mid = f"bh_{self.attempt[:12]}"
        self.phase = "idle"
        self.subagents = 0

    def spawn(self, _args: tuple[str, ...]) -> subprocess.Popen[bytes]:
        witness = (
            attempt_opencode.TerminalRecord(self.sock, self.source, b"$0", b"%0", self.handle)
            if self.with_witness
            else None
        )
        attempt_opencode.record_terminal(
            self.directory,
            self.attempt,
            self.directory,
            self.tmux_pid,
            self.pane_pid,
            witness=witness,
        )
        return Mock(pid=self.tmux_pid)

    def launcher(self, _req: Request, _attempt: str) -> attempt_start.FleetLauncher:
        return attempt_start.FleetLauncher(
            {"worker": Engine("opencode", "provider/model", "none")},
            self.role,
            self.directory,
            self.spawn,
            opencode_cwd=self.directory,
        )

    def call(self, args: tuple[str, ...]) -> JSON:
        self.root["phase"] = self.phase
        self.root["activity"] = {"subagents": self.subagents}
        reply: JSON
        match args:
            case ("hooklinesinker", "sessions", "--json"):
                return {"protocol": 1, "sessions": [self.root], "problems": []}
            case ("bellhop", "agents", "--json"):
                reply = {"agents": []}
            case ("bellhop", "sessions", "--session", sid, "--json") if sid == self.sid:
                reply = {"sessions": [self.route]}
            case ("callboard", "join", handle, "--native-session", sid, "--json"):
                person = {"handle": handle, "kind": "agent", "route": sid}
                self.people = [person]
                reply = {"participant": person, "displaced": []}
            case ("callboard", "who", "--json"):
                reply = {"participants": self.people, "you": self.handle, "you_from": "session"}
            case ("bellhop", "whoami", "--json"):
                reply = {"session": {"session_id": self.sid, "harness": "opencode", "agent": None}}
            case ("bellhop", "send", "--key", key, sid, body, "--session-only", "--json"):
                self.sent[key] = body
                reply = {
                    "message": {
                        "id": self.mid,
                        "key": key,
                        "state": "confirmed",
                        "target": {
                            "kind": "session",
                            "harness": "opencode",
                            "agent": None,
                            "session_id": sid,
                            "process_generation": {
                                "pid": self.server_pid,
                                "started_at": STAMP.isoformat(),
                            },
                        },
                        "route": "opencode-plugin",
                    }
                }
            case _:
                pytest.fail(f"unexpected call {args}")
        return {**OK, **reply}

    def exchange(self) -> attempt_readiness.Exchange:
        with transaction(self.directory, initialize=False, read_only=True) as db:
            exchange = attempt_readiness.saved_exchange(db, self.attempt)
        assert exchange is not None
        return exchange

    def start_ready(self) -> None:
        self.patch.setenv("OPENCODE_SESSION_ID", self.sid)
        self.table[os.getpid()] = Process(self.server_pid, STAMP, "slimemold")
        attempt_start.advance_startup(
            self.directory,
            self.receipt,
            self.launcher,
            self.call,
            deadline=self.deadline,
            lead="lead",
            origin_call=lambda *_: pytest.fail("unexpected origin"),
        )
        attempt_start.advance_startup(
            self.directory,
            self.receipt,
            self.launcher,
            self.call,
            deadline=self.deadline,
            lead="lead",
            origin_call=lambda *_: pytest.fail("unexpected origin"),
        )
        result = attempt_readiness.answer_startup(
            self.directory, self.attempt, self.exchange().challenge, self.call
        )
        assert result.state == "ready"

    def remove_processes(self) -> None:
        for pid in (self.tmux_pid, self.pane_pid, self.wrapper_pid, self.server_pid):
            self.table.pop(pid, None)


def _patch_env(
    monkeypatch: pytest.MonkeyPatch, table: dict[int, Process], birth_map: dict[int, int]
) -> None:
    monkeypatch.setattr(
        service_policy,
        "installed_start_decision",
        lambda: service_policy.StartDecision("allowed", "fixture"),
    )
    monkeypatch.setattr(attempt_opencode, "processes", lambda: table)
    monkeypatch.setattr(attempt_readiness, "processes", lambda **_: table)
    monkeypatch.setattr(attempt_finish, "processes", lambda **_: table)
    monkeypatch.setattr(attempt_exit, "processes", lambda **_: table)
    monkeypatch.setattr(opencode_control, "processes", lambda: table)
    monkeypatch.setattr(recorded_sessions, "processes", lambda: table)
    monkeypatch.setattr(
        attempt_opencode,
        "read_process_identity",
        lambda pid: SimpleNamespace(uid=os.getuid(), started_us=birth_map[pid]),
    )
    monkeypatch.setattr(
        opencode_control,
        "read_process_identity",
        lambda pid: SimpleNamespace(uid=os.getuid(), started_us=birth_map[pid]),
    )
    orig_lstat = Path.lstat

    def fake_lstat(path: Path) -> object:
        if path.name.startswith("opencode-") and path.name.endswith(".tmux"):
            return SimpleNamespace(st_mode=0o140600, st_dev=1, st_ino=1010)
        return orig_lstat(path)

    monkeypatch.setattr(Path, "lstat", fake_lstat)


@pytest.fixture
def oc_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[OpenCodeWorker, OpenCodeWorker, dict[int, Process], dict[int, int]]:
    table: dict[int, Process] = {1: Process(0, STAMP, "/init")}
    birth_map: dict[int, int] = {}
    _patch_env(monkeypatch, table, birth_map)
    orig_lstat = Path.lstat
    first = OpenCodeWorker(
        tmp_path, monkeypatch, task="first", base_pid=10, table=table, birth_map=birth_map
    )
    second = OpenCodeWorker(
        tmp_path, monkeypatch, task="second", base_pid=30, table=table, birth_map=birth_map
    )
    sources = {first.sock: first.source, second.sock: second.source}

    def fake_lstat(path: Path) -> object:
        if path in sources:
            dev, ino = sources[path]
            return SimpleNamespace(st_mode=0o140600, st_dev=dev, st_ino=ino)
        return orig_lstat(path)

    monkeypatch.setattr(Path, "lstat", fake_lstat)
    monkeypatch.setattr(
        opencode_control, "socket_id", lambda p: sources.get(p) if p in sources else None
    )
    monkeypatch.setattr(
        origin_terminal, "socket_id", lambda p: sources.get(p) if p in sources else None
    )
    return first, second, table, birth_map


def test_claim_accept_merged_finish_and_close_with_sibling_isolated(
    oc_pair: tuple[OpenCodeWorker, OpenCodeWorker, dict[int, Process], dict[int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second, table, _ = oc_pair
    first.start_ready()
    second.start_ready()
    monkeypatch.setenv("OPENCODE_SESSION_ID", first.sid)
    table[os.getpid()] = Process(first.server_pid, STAMP, "slimemold")
    monkeypatch.setattr(attempt_pulls, "verify_github", lambda *_, **__: "OPEN")
    monkeypatch.setattr(
        accept_merges,
        "observe_merged",
        lambda task, required, _s: attempt_finish.PullRequests(
            frozenset(required), dict.fromkeys(required, MERGE_SHA)
        ),
    )
    config = first.directory / "poll.toml"
    config.write_text(
        'dev = "dev-bot"\nmaintainer = "maint"\nalerts_room = "alerts"\n'
        '[repo."owner/widgets"]\nlead = "lead"\nreview = "author"\n'
    )

    task, created = attempt_pulls.claim_pull(
        first.directory, ("owner/widgets", 12), POLL_SETTINGS, first.call
    )
    assert (task.attempt_id, created) == (first.attempt, True)
    monkeypatch.setenv("OPENCODE_SESSION_ID", second.sid)
    table[os.getpid()] = Process(second.server_pid, STAMP, "slimemold")
    with pytest.raises(ValueError, match="already claimed"):
        attempt_pulls.claim_pull(first.directory, ("owner/widgets", 12), POLL_SETTINGS, second.call)

    with pytest.raises(ValueError, match="dispatching lead"):
        accept_merges.accept_merges(
            first.directory, first.attempt, [PR_URL], lambda: "other-lead", config
        )
    accepted_at = accept_merges.accept_merges(
        first.directory, first.attempt, [PR_URL], lambda: "lead", config
    )
    assert accepted_at > 0

    # Accepted attempt rejects additional claims via both app guard and SQLite trigger.
    with (
        transaction(first.directory, initialize=False) as db,
        pytest.raises(sqlite3.IntegrityError, match="already accepted"),
    ):
        db.execute("INSERT INTO attempt_pulls VALUES ('owner/widgets', 99, ?)", (first.attempt,))

    monkeypatch.setenv("OPENCODE_SESSION_ID", first.sid)
    table[os.getpid()] = Process(first.server_pid, STAMP, "slimemold")
    wrong = attempt_finish.FinishReport("merged", "done", {PR_URL: "b" * 40})
    with pytest.raises(ValueError, match="does not match"):
        attempt_finish.finish_attempt(
            first.directory,
            wrong,
            first.call,
            attempt_finish.StoredObservation(attempt_accept.observe_merged_acceptance),
        )
    good = attempt_finish.FinishReport("merged", "done", {PR_URL: MERGE_SHA})
    receipt = attempt_finish.finish_attempt(
        first.directory,
        good,
        first.call,
        attempt_finish.StoredObservation(attempt_accept.observe_merged_acceptance),
    )
    assert (
        attempt_finish.finish_attempt(
            first.directory,
            good,
            first.call,
            attempt_finish.StoredObservation(attempt_accept.observe_merged_acceptance),
        )
        == receipt
    )

    with pytest.raises(ValueError, match="dispatching lead"):
        attempt_shutdown.close_spore(first.directory, receipt, lambda: "other-lead")

    def quit_and_stop(
        start: attempt_opencode.Start,
        witness: attempt_opencode.TerminalWitness,
        *_args: object,
        mode: str,
        claim: object,
        **_kw: object,
    ) -> opencode_control.QuitOutcome:
        assert mode == "idle"
        assert start.terminal == Generation(first.tmux_pid, STAMP_SEC)
        assert callable(claim)
        assert claim() is None
        first.remove_processes()
        return opencode_control.QuitOutcome(None, exit_started=True)

    monkeypatch.setattr(opencode_control, "request_quit", quit_and_stop)
    state = attempt_shutdown.close_spore(
        first.directory, receipt, lambda: "lead", env={}, call=first.call
    )
    assert state == "exited"

    # Sibling remains completely live and untouched.
    assert Generation(second.tmux_pid, STAMP_SEC).live(table)
    assert Generation(second.server_pid, STAMP_SEC).live(table)
    rows = {r["attempt"]: r for r in spore_list.list_dispatches(first.directory)["dispatches"]}
    assert rows[first.attempt]["outcome"] == "merged"
    assert rows[first.attempt]["exited_at"] is not None
    assert rows[second.attempt]["outcome"] == "ready"
    assert rows[second.attempt]["exited_at"] is None


def test_accept_diagnosed_drop_and_wrong_caller_refusals(
    oc_pair: tuple[OpenCodeWorker, OpenCodeWorker, dict[int, Process], dict[int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second, table, _ = oc_pair
    first.start_ready()
    second.start_ready()
    with pytest.raises(ValueError, match="dispatching lead"):
        attempt_accept.accept_diagnosis(
            first.directory, first.attempt, [["f1", "ok", "src:1"]], lambda: "wrong"
        )
    when = attempt_accept.accept_diagnosis(
        first.directory, first.attempt, [["f1", "ok", "src:1"]], lambda: "lead"
    )
    assert (
        attempt_accept.accept_diagnosis(
            first.directory, first.attempt, [["f1", "ok", "src:1"]], lambda: "lead"
        )
        == when
    )

    # Wrong caller outside the OpenCode server cannot finish.
    monkeypatch.setenv("OPENCODE_SESSION_ID", first.sid)
    table[os.getpid()] = Process(1, STAMP, "slimemold")
    report = attempt_finish.FinishReport("diagnosed", "done", {"f1": "ok"})
    with pytest.raises(ValueError, match="does not own exactly one"):
        attempt_finish.finish_attempt(
            first.directory,
            report,
            first.call,
            attempt_finish.StoredObservation(attempt_accept.observe_diagnosis),
        )

    # Sibling caller with spoofed session ID cannot finish first attempt.
    table[os.getpid()] = Process(second.server_pid, STAMP, "slimemold")
    with pytest.raises(ValueError, match="joined session"):
        attempt_finish.finish_attempt(
            first.directory,
            report,
            second.call,
            attempt_finish.StoredObservation(attempt_accept.observe_diagnosis),
        )

    # First worker behind staying injector finishes normally.
    table[os.getpid()] = Process(first.server_pid, STAMP, "slimemold")
    receipt = attempt_finish.finish_attempt(
        first.directory,
        report,
        first.call,
        attempt_finish.StoredObservation(attempt_accept.observe_diagnosis),
    )
    with pytest.raises(ValueError, match="already finished"):
        attempt_drop.record_drop(first.directory, first.attempt, "too late", lambda: "lead")
    with (
        transaction(first.directory, initialize=False) as db,
        pytest.raises(sqlite3.IntegrityError, match="already finished"),
    ):
        db.execute(
            "INSERT INTO attempt_drops VALUES (?, ?, ?)",
            (first.attempt, "d" * 32, "bypassed app guard"),
        )

    # Drop -> finish flow on second worker.
    decision = attempt_drop.record_drop(
        second.directory, second.attempt, "obsolete", lambda: "lead"
    )
    monkeypatch.setenv("OPENCODE_SESSION_ID", second.sid)
    table[os.getpid()] = Process(second.server_pid, STAMP, "slimemold")
    drop_receipt = attempt_finish.finish_attempt(
        second.directory,
        attempt_finish.FinishReport("dropped", "stopped", {"decision": decision}),
        second.call,
        lambda task: attempt_drop.observe_drop(second.directory, task),
    )
    assert drop_receipt != receipt
    rows = {r["attempt"]: r for r in spore_list.list_dispatches(first.directory)["dispatches"]}
    assert rows[first.attempt]["outcome"] == "diagnosed"
    assert rows[second.attempt]["outcome"] == "dropped"


def test_close_checks_all_pinned_processes_and_clock_tick_records_exited_at(
    oc_pair: tuple[OpenCodeWorker, OpenCodeWorker, dict[int, Process], dict[int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, _, table, _ = oc_pair
    first.start_ready()
    attempt_accept.accept_diagnosis(
        first.directory, first.attempt, [["f1", "ok", "src:1"]], lambda: "lead"
    )
    monkeypatch.setenv("OPENCODE_SESSION_ID", first.sid)
    table[os.getpid()] = Process(first.server_pid, STAMP, "slimemold")
    receipt = attempt_finish.finish_attempt(
        first.directory,
        attempt_finish.FinishReport("diagnosed", "done", {"f1": "ok"}),
        first.call,
        attempt_finish.StoredObservation(attempt_accept.observe_diagnosis),
    )
    calls = 0

    def slow_quit(*_args: object, claim: object, **_kw: object) -> opencode_control.QuitOutcome:
        nonlocal calls
        calls += 1
        assert callable(claim)
        assert claim() is None
        return opencode_control.QuitOutcome(None, exit_started=True)

    monkeypatch.setattr(opencode_control, "EXIT_SECONDS", 0.0)
    monkeypatch.setattr(opencode_control, "request_quit", slow_quit)
    assert (
        attempt_shutdown.close_spore(
            first.directory, receipt, lambda: "lead", env={}, call=first.call
        )
        == "accepted"
    )
    # Retry never resends quit while submission is submitted.
    assert (
        attempt_shutdown.close_spore(
            first.directory, receipt, lambda: "lead", env={}, call=first.call
        )
        == "accepted"
    )
    assert calls == 1

    # Leaving only tmux alive keeps exit unverified and flags dispatch_exit_conflict if forged.
    del table[first.server_pid]
    del table[first.wrapper_pid]
    del table[first.pane_pid]
    attempt_exit.verify_pending_closes(first.directory, Deadline(time.monotonic() + 10))
    rows = {r["attempt"]: r for r in spore_list.list_dispatches(first.directory)["dispatches"]}
    assert rows[first.attempt]["exited_at"] is None

    # Once tmux exits too, clock tick records exited_at across every reader.
    del table[first.tmux_pid]
    attempt_exit.verify_pending_closes(first.directory, Deadline(time.monotonic() + 10))
    rows = {r["attempt"]: r for r in spore_list.list_dispatches(first.directory)["dispatches"]}
    assert rows[first.attempt]["exited_at"] is not None
    snapshot = attempt_snapshot.read_snapshot(first.directory)
    assert snapshot is not None
    first_snap = next(r for r in snapshot["attempts"] if r["attempt"] == first.attempt)
    assert first_snap["state"] == "verified_exit"
    assert classify([], {}, table, int(time.time()), attempts=snapshot["attempts"]) == {
        "status": "ok",
        "issues": [],
        "findings": [],
    }
    doc = recorded_sessions.document(first.directory, lambda: ({}, [], True), env={})
    sessions = doc["sessions"]
    assert isinstance(sessions, list)
    rec = next(s for s in sessions if s["session_id"] == first.sid)
    assert rec["running"] is False
    assert rec["ended_at"] is not None


def test_close_refusal_rolls_back_submission_and_pre_upgrade_missing_witness(
    oc_pair: tuple[OpenCodeWorker, OpenCodeWorker, dict[int, Process], dict[int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second, table, _ = oc_pair
    first.with_witness = False
    first.start_ready()
    second.start_ready()
    attempt_accept.accept_diagnosis(
        first.directory, first.attempt, [["f1", "ok", "src:1"]], lambda: "lead"
    )
    attempt_accept.accept_diagnosis(
        second.directory, second.attempt, [["f1", "ok", "src:1"]], lambda: "lead"
    )
    monkeypatch.setenv("OPENCODE_SESSION_ID", first.sid)
    table[os.getpid()] = Process(first.server_pid, STAMP, "slimemold")
    first_receipt = attempt_finish.finish_attempt(
        first.directory,
        attempt_finish.FinishReport("diagnosed", "done", {"f1": "ok"}),
        first.call,
        attempt_finish.StoredObservation(attempt_accept.observe_diagnosis),
    )
    notes: list[str] = []
    assert (
        attempt_shutdown.close_spore(
            first.directory, first_receipt, lambda: "lead", env={}, on_refusal=notes.append
        )
        == "requested"
    )
    assert notes == [opencode_control.NO_WITNESS]
    first.remove_processes()
    assert attempt_shutdown.close_spore(first.directory, first_receipt, lambda: "lead") == "exited"

    monkeypatch.setenv("OPENCODE_SESSION_ID", second.sid)
    table[os.getpid()] = Process(second.server_pid, STAMP, "slimemold")
    second_receipt = attempt_finish.finish_attempt(
        second.directory,
        attempt_finish.FinishReport("diagnosed", "done", {"f1": "ok"}),
        second.call,
        attempt_finish.StoredObservation(attempt_accept.observe_diagnosis),
    )
    monkeypatch.setattr(
        opencode_control,
        "request_quit",
        lambda *_a, **_k: opencode_control.QuitOutcome("busy right now", exit_started=False),
    )
    second_notes: list[str] = []
    assert (
        attempt_shutdown.close_spore(
            second.directory, second_receipt, lambda: "lead", env={}, on_refusal=second_notes.append
        )
        == "requested"
    )
    assert second_notes == ["busy right now"]
    with transaction(second.directory, initialize=False, read_only=True) as db:
        sub = db.execute(
            "SELECT submission FROM attempt_opencode_shutdowns WHERE finish_receipt=?",
            (second_receipt,),
        ).fetchone()[0]
    assert sub == "pending"


def test_retire_live_ready_blocks_writes_and_isolates_sibling(
    oc_pair: tuple[OpenCodeWorker, OpenCodeWorker, dict[int, Process], dict[int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second, table, _ = oc_pair
    first.start_ready()
    second.start_ready()
    with pytest.raises(ValueError, match="dispatching lead"):
        attempt_retire.retire(first.directory, first.attempt, lambda: "other")

    def quit_first(
        *_a: object, mode: str, claim: object, **_k: object
    ) -> opencode_control.QuitOutcome:
        assert mode == "idle"
        assert callable(claim)
        assert claim() is None
        first.remove_processes()
        return opencode_control.QuitOutcome(None, exit_started=True)

    monkeypatch.setattr(opencode_control, "request_quit", quit_first)
    retired = attempt_retire.retire(
        first.directory, first.attempt, lambda: "lead", env={}, call=first.call
    )
    assert retired.state == "exited"
    assert retired.queued_at is not None
    assert retired.exited_at is not None
    assert attempt_retire.retire(first.directory, first.attempt, lambda: "lead") == retired

    with transaction(first.directory, initialize=False, read_only=True) as db:
        assert retirement_record.requested(db, first.attempt)
    with pytest.raises(ValueError, match="retirement"):
        attempt_drop.record_drop(first.directory, first.attempt, "nope", lambda: "lead")
    with pytest.raises(ValueError, match="retirement"):
        attempt_accept.accept_diagnosis(
            first.directory, first.attempt, [["f1", "ok", "src:1"]], lambda: "lead"
        )
    with transaction(first.directory, initialize=False) as db:
        for sql in (
            "INSERT INTO attempt_opencode_finishes VALUES (?, '11111111111111111111111111111111', '{}')",
            "INSERT INTO attempt_opencode_acceptances VALUES (?, 'lead', 1, 'diagnosed', '{}')",
            "INSERT INTO attempt_drops VALUES (?, '22222222222222222222222222222222', 'x')",
            "INSERT INTO attempt_pulls VALUES ('owner/widgets', 55, ?)",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="retirement"):
                db.execute(sql, (first.attempt,))

    # Sibling still runs cleanly.
    assert Generation(second.tmux_pid, STAMP_SEC).live(table)
    snapshot = attempt_snapshot.read_snapshot(first.directory)
    assert snapshot is not None
    snap_first = next(r for r in snapshot["attempts"] if r["attempt"] == first.attempt)
    assert snap_first["retirement"] == "exited"
    assert classify([], {}, table, int(time.time()), attempts=snapshot["attempts"]) == {
        "status": "ok",
        "issues": [],
        "findings": [],
    }
    rows = {r["attempt"]: r for r in spore_list.list_dispatches(first.directory)["dispatches"]}
    assert rows[first.attempt]["outcome"] == "retired"
    assert rows[first.attempt]["exited_at"] == retired.exited_at
    assert rows[second.attempt]["outcome"] == "ready"
    with transaction(first.directory, initialize=False) as db:
        db.execute(
            "UPDATE attempt_opencode SET tmux_started_at=tmux_started_at+1 WHERE attempt_id=?",
            (first.attempt,),
        )
    with pytest.raises(ValueError, match="target changed"):
        attempt_retire.retire(first.directory, first.attempt, lambda: "lead")


def test_failed_start_unpinned_and_pinned_reported_and_retired(
    oc_pair: tuple[OpenCodeWorker, OpenCodeWorker, dict[int, Process], dict[int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second, table, _ = oc_pair
    second.start_ready()

    # Reserve and spawn first WITHOUT pinning a server (unpinned failed start).
    attempt_start.advance_startup(
        first.directory,
        first.receipt,
        first.launcher,
        lambda *_: {"protocol": 1, "sessions": [], "problems": []},
        deadline=first.deadline,
        lead="lead",
        origin_call=lambda *_: pytest.fail("unexpected origin"),
    )
    del table[first.server_pid]
    attempt_readiness.record_start_failure(first.directory, first.attempt, "failed before server")
    snapshot = attempt_snapshot.read_snapshot(first.directory)
    assert snapshot is not None
    report = classify([], {}, table, int(time.time()), attempts=snapshot["attempts"])
    assert report["status"] == "ok"
    assert report["issues"] == []
    findings = report["findings"]
    assert isinstance(findings, list)
    assert len(findings) == 1
    finding = findings[0]
    assert isinstance(finding, dict)
    assert finding["agent"] == first.handle
    assert finding["harness"] == "opencode"
    assert finding["reason"] == "unbound"
    assert finding["task"] == "widgets/first"
    assert finding["lead"] == "lead"
    procs = finding["processes"]
    assert isinstance(procs, list)
    assert {p["pid"] for p in procs} == {first.tmux_pid, first.pane_pid}

    def quit_failed(
        *_a: object, mode: str, claim: object, **_k: object
    ) -> opencode_control.QuitOutcome:
        assert mode == "failed"
        assert callable(claim)
        assert claim() is None
        table.pop(first.tmux_pid, None)
        table.pop(first.pane_pid, None)
        table.pop(first.wrapper_pid, None)
        return opencode_control.QuitOutcome(None, exit_started=True)

    monkeypatch.setattr(opencode_control, "request_quit", quit_failed)
    retired = attempt_retire.retire(first.directory, first.attempt, lambda: "lead", env={})
    assert retired.state == "exited"

    snapshot_after = attempt_snapshot.read_snapshot(first.directory)
    assert snapshot_after is not None
    first_snap = next(r for r in snapshot_after["attempts"] if r["attempt"] == first.attempt)
    assert first_snap["failed_start_retirement"] == "exited"
    assert classify([], {}, table, int(time.time()), attempts=snapshot_after["attempts"]) == {
        "status": "ok",
        "issues": [],
        "findings": [],
    }
    rows = {r["attempt"]: r for r in spore_list.list_dispatches(first.directory)["dispatches"]}
    assert rows[first.attempt]["outcome"] == "failed"
    assert rows[first.attempt]["exited_at"] == retired.exited_at
    assert Generation(second.server_pid, STAMP_SEC).live(table)


def test_failed_start_pinned_and_bound_session_exit_reflected_in_recorded_sessions(
    oc_pair: tuple[OpenCodeWorker, OpenCodeWorker, dict[int, Process], dict[int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, _, table, _ = oc_pair
    monkeypatch.setattr(
        attempt_start,
        "advance_startup",
        attempt_start.advance_startup,
    )
    attempt_start.advance_startup(
        first.directory,
        first.receipt,
        first.launcher,
        first.call,
        deadline=first.deadline,
        lead="lead",
        origin_call=lambda *_: pytest.fail("unexpected origin"),
    )
    attempt_readiness.record_start_failure(first.directory, first.attempt, "reply timed out")
    snapshot = attempt_snapshot.read_snapshot(first.directory)
    assert snapshot is not None
    report = classify([], {}, table, int(time.time()), attempts=snapshot["attempts"])
    findings = report["findings"]
    assert isinstance(findings, list)
    assert len(findings) == 1
    procs = findings[0]["processes"]
    assert isinstance(procs, list)
    assert {p["pid"] for p in procs} == {
        first.tmux_pid,
        first.pane_pid,
        first.server_pid,
    }
    first.remove_processes()
    table[os.getpid()] = Process(1, STAMP, "slimemold")
    retired = attempt_retire.retire(first.directory, first.attempt, lambda: "lead", env={})
    assert retired.state == "exited"
    assert retired.queued_at is None
    doc = recorded_sessions.document(first.directory, lambda: ({}, [], True), env={})
    assert doc["sessions"] == []
    problems = doc["problems"]
    assert isinstance(problems, list)
    assert "recorded exit does not belong" not in " ".join(str(p) for p in problems)


def test_finished_finding_and_exit_conflict_guards(
    oc_pair: tuple[OpenCodeWorker, OpenCodeWorker, dict[int, Process], dict[int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, _, table, _ = oc_pair
    first.start_ready()
    attempt_accept.accept_diagnosis(
        first.directory, first.attempt, [["f1", "ok", "src:1"]], lambda: "lead"
    )
    monkeypatch.setenv("OPENCODE_SESSION_ID", first.sid)
    table[os.getpid()] = Process(first.server_pid, STAMP, "slimemold")
    receipt = attempt_finish.finish_attempt(
        first.directory,
        attempt_finish.FinishReport("diagnosed", "done", {"f1": "ok"}),
        first.call,
        attempt_finish.StoredObservation(attempt_accept.observe_diagnosis),
    )
    snapshot = attempt_snapshot.read_snapshot(first.directory)
    assert snapshot is not None
    report = classify(
        [], {}, table, int(time.time()) + FINISH_GRACE + 10, attempts=snapshot["attempts"]
    )
    assert report["status"] == "ok"
    findings = report["findings"]
    assert isinstance(findings, list)
    assert len(findings) == 1
    assert findings[0]["reason"] == "finished"
    assert findings[0]["finish_receipt"] == receipt

    # Mark exit in DB while tmux is still live -> dispatch_exit_conflict.
    with transaction(first.directory, initialize=False) as db:
        db.execute(attempt_opencode.SHUTDOWNS_SCHEMA)
        db.execute(
            "INSERT INTO attempt_opencode_shutdowns VALUES (?, ?, 'submitted', ?)",
            (receipt, int(time.time()), int(time.time())),
        )
    del table[first.server_pid]
    del table[first.wrapper_pid]
    del table[first.pane_pid]
    conflict = attempt_snapshot.read_snapshot(first.directory)
    assert conflict is not None
    assert classify([], {}, table, int(time.time()), attempts=conflict["attempts"])["issues"] == [
        "dispatch_exit_conflict"
    ]


def test_opencode_control_prompt_guard_and_busy_checks(
    oc_pair: tuple[OpenCodeWorker, OpenCodeWorker, dict[int, Process], dict[int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, _, table, birth_map = oc_pair
    first.start_ready()
    assert opencode_control.empty_opencode_prompt(IDLE_SCREEN, IDLE_CURSOR) == 2
    assert opencode_control.empty_opencode_prompt(IDLE_SCREEN, b"13|2|1\n") is None
    assert opencode_control.empty_opencode_prompt(IDLE_SCREEN, b"5|2|0\n") is None
    draft_screen = IDLE_SCREEN.replace(
        b"  \x1b[38;2;92;156;245m\xe2\x94\x83\x1b[0m   \n  \x1b[38;2;92;156;245m\xe2\x94\x83\x1b[0m  Build",
        b"  \x1b[38;2;92;156;245m\xe2\x94\x83\x1b[0m  draft\n  \x1b[38;2;92;156;245m\xe2\x94\x83\x1b[0m  Build",
        1,
    )
    assert draft_screen != IDLE_SCREEN
    assert opencode_control.empty_opencode_prompt(draft_screen, IDLE_CURSOR) is None
    busy_screen = IDLE_SCREEN.replace(b"ctrl+p commands", b"esc interrupt  ctrl+p commands")
    assert opencode_control.empty_opencode_prompt(busy_screen, IDLE_CURSOR) is None

    with transaction(first.directory, initialize=False, read_only=True) as db:
        start = attempt_opencode.stored(db, first.attempt)
        witness = attempt_opencode.stored_witness(db, first.attempt)
    assert start is not None and witness is not None
    expr = opencode_control.guard(start, witness, attached=0, row=2)
    for token in (
        "server_sessions",
        "session_attached",
        "pane_in_mode",
        "pane_dead",
        "cursor_x",
        "cursor_y",
        "pane_pid",
    ):
        assert token in expr

    def ok_client(
        _sock: Path, _cmd: tuple[str, ...], _dl: float
    ) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(
            (),
            0,
            f"{first.tmux_pid}|$0|%0|{first.pane_pid}|0|1|1|1|{first.handle}\n".encode(),
            b"",
        )

    def fake_id(pid: int) -> Identity:
        return Identity(pid, table[pid].parent, birth_map[pid])

    monkeypatch.setattr(opencode_control, "identity", fake_id)
    monkeypatch.setattr(origin_terminal, "identity", fake_id)
    assert (
        opencode_control.probe_opencode(start, witness, ok_client, time.monotonic() + 5) == "owned"
    )
    birth_map[first.server_pid] = STAMP_US + 5
    assert (
        opencode_control.probe_opencode(start, witness, ok_client, time.monotonic() + 5)
        == "mismatch"
    )
    birth_map[first.server_pid] = STAMP_US
    birth_map[first.tmux_pid] = STAMP_US + 5
    assert (
        opencode_control.probe_opencode(start, witness, ok_client, time.monotonic() + 5)
        == "mismatch"
    )
    birth_map[first.tmux_pid] = STAMP_US
    birth_map[first.pane_pid] = STAMP_US + 5
    assert (
        opencode_control.probe_opencode(start, witness, ok_client, time.monotonic() + 5)
        == "mismatch"
    )
    birth_map[first.pane_pid] = STAMP_US
    orig_parent = table[first.pane_pid].parent
    table[first.pane_pid] = Process(1, STAMP, "/bin/sh")
    assert (
        opencode_control.probe_opencode(start, witness, ok_client, time.monotonic() + 5)
        == "mismatch"
    )
    table[first.pane_pid] = Process(orig_parent, STAMP, "/bin/sh")
    bad_wrapper = table[first.wrapper_pid]
    table[first.wrapper_pid] = Process(1, STAMP, "/bin/opencode")
    assert (
        opencode_control.probe_opencode(start, witness, ok_client, time.monotonic() + 5)
        == "mismatch"
    )
    table[first.wrapper_pid] = bad_wrapper
    with monkeypatch.context() as mp:
        mp.setattr(opencode_control, "socket_id", lambda _p: (9, 999))
        assert (
            opencode_control.probe_opencode(start, witness, ok_client, time.monotonic() + 5)
            == "mismatch"
        )

    assert (
        opencode_control.opencode_busy_reason(first.attempt, start, first.sid, {}, call=first.call)
        is None
    )
    first.phase = "working"
    assert "working" in (
        opencode_control.opencode_busy_reason(first.attempt, start, first.sid, {}, call=first.call)
        or ""
    )
    first.phase = "idle"
    first.subagents = 1
    assert "subagents" in (
        opencode_control.opencode_busy_reason(first.attempt, start, first.sid, {}, call=first.call)
        or ""
    )


def test_send_quit_refusal_and_second_ctrl_c_safety(
    oc_pair: tuple[OpenCodeWorker, OpenCodeWorker, dict[int, Process], dict[int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, _, table, _ = oc_pair
    first.start_ready()
    with transaction(first.directory, initialize=False, read_only=True) as db:
        start = attempt_opencode.stored(db, first.attempt)
        witness = attempt_opencode.stored_witness(db, first.attempt)
    assert start is not None and witness is not None
    monkeypatch.setattr(opencode_control, "_require_owned", lambda *_a, **_k: None)

    sent: list[str] = []
    started = False

    def mark() -> None:
        nonlocal started
        started = True

    monkeypatch.setattr(
        opencode_control,
        "_send_key",
        lambda _s, _w, _c, key, **_k: sent.append(key),
    )
    monkeypatch.setattr(opencode_control, "CTRL_C_PAUSE_SECONDS", 0.0)
    monkeypatch.setattr(
        opencode_control,
        "_require_prompt",
        lambda *_a, **_k: (_ for _ in ()).throw(Refused("draft")),
    )
    with pytest.raises(Refused, match="draft"):
        opencode_control.send_quit(
            start,
            witness,
            Mock(),
            time.monotonic() + 5,
            mode="idle",
            busy=lambda: None,
            claim=lambda: None,
            mark_sending=mark,
        )
    assert not started and not sent

    # Failed-start sends C-c twice while alive.
    opencode_control.send_quit(
        start,
        witness,
        Mock(),
        time.monotonic() + 5,
        mode="failed",
        busy=lambda: "ignored",
        claim=lambda: None,
        mark_sending=mark,
    )
    assert started and sent == ["C-c", "C-c"]

    # If server exited after first C-c, second C-c is skipped.
    sent.clear()
    monkeypatch.setattr(
        opencode_control,
        "_send_key",
        lambda _s, _w, _c, key, **_k: (sent.append(key), table.pop(first.server_pid, None)),
    )
    opencode_control.send_quit(
        start,
        witness,
        Mock(),
        time.monotonic() + 5,
        mode="failed",
        busy=lambda: None,
        claim=lambda: None,
        mark_sending=mark,
    )
    assert sent == ["C-c"]


def test_cli_close_and_retire_opencode_output(
    oc_pair: tuple[OpenCodeWorker, OpenCodeWorker, dict[int, Process], dict[int, int]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    first, _, table, _ = oc_pair
    first.start_ready()
    attempt_accept.accept_diagnosis(
        first.directory, first.attempt, [["f1", "ok", "src:1"]], lambda: "lead"
    )
    monkeypatch.setenv("OPENCODE_SESSION_ID", first.sid)
    table[os.getpid()] = Process(first.server_pid, STAMP, "slimemold")
    receipt = attempt_finish.finish_attempt(
        first.directory,
        attempt_finish.FinishReport("diagnosed", "done", {"f1": "ok"}),
        first.call,
        attempt_finish.StoredObservation(attempt_accept.observe_diagnosis),
    )
    monkeypatch.setattr(common, "clock_state_dir", lambda _: first.directory)
    monkeypatch.setattr(common, "calling_agent", lambda *_a: "lead")
    monkeypatch.setattr(spores_cli, "managed_lead", lambda _d: lambda: "lead")

    def close_quit(*_a: object, claim: object, **_k: object) -> opencode_control.QuitOutcome:
        assert callable(claim)
        claim()
        first.remove_processes()
        return opencode_control.QuitOutcome(None, True)

    monkeypatch.setattr(opencode_control, "request_quit", close_quit)
    assert cli.main(["spore", "close", receipt]) == 0
    assert json.loads(capsys.readouterr().out) == {"receipt": receipt, "state": "exited"}


def test_claim_refused_after_drop_finish_and_retire_and_no_terminal_failed_retire(
    oc_pair: tuple[OpenCodeWorker, OpenCodeWorker, dict[int, Process], dict[int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second, table, _ = oc_pair
    first.start_ready()
    monkeypatch.setattr(attempt_pulls, "verify_github", lambda *_, **__: "OPEN")
    monkeypatch.setenv("OPENCODE_SESSION_ID", first.sid)
    table[os.getpid()] = Process(first.server_pid, STAMP, "slimemold")
    attempt_drop.record_drop(first.directory, first.attempt, "stop", lambda: "lead")
    with pytest.raises(ValueError, match="dropped"):
        attempt_pulls.claim_pull(first.directory, ("owner/widgets", 15), POLL_SETTINGS, first.call)
    decision = attempt_drop.record_drop(first.directory, first.attempt, "stop", lambda: "lead")
    fin = attempt_finish.finish_attempt(
        first.directory,
        attempt_finish.FinishReport("dropped", "done", {"decision": decision}),
        first.call,
        lambda task: attempt_drop.observe_drop(first.directory, task),
    )
    with pytest.raises(ValueError, match="already finished"):
        attempt_retire.retire(first.directory, first.attempt, lambda: "lead")
    with pytest.raises(ValueError, match="finished"):
        attempt_pulls.claim_pull(first.directory, ("owner/widgets", 16), POLL_SETTINGS, first.call)
    assert fin

    # Failed start with no terminal launched retires directly as exited.
    attempt_start.advance_startup(
        second.directory,
        second.receipt,
        lambda req, att: attempt_start.FleetLauncher(
            {"worker": Engine("opencode", "provider/model", "none")},
            second.role,
            second.directory,
            lambda _a: (_ for _ in ()).throw(OSError("tmux failed")),
            opencode_cwd=second.directory,
        ),
        second.call,
        deadline=second.deadline,
        lead="lead",
        origin_call=lambda *_: pytest.fail("unexpected origin"),
    )
    retired = attempt_retire.retire(second.directory, second.attempt, lambda: "lead", env={})
    assert retired.state == "exited"
    assert retired.queued_at is None
    assert retired.exited_at is not None


def test_opencode_transfer_allows_live_retirement_and_refuses_failed_retirement(
    oc_pair: tuple[OpenCodeWorker, OpenCodeWorker, dict[int, Process], dict[int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second, table, _ = oc_pair
    first.start_ready()
    second.start_ready()
    monkeypatch.setattr(attempt_pulls, "verify_github", lambda *_, **__: "OPEN")
    monkeypatch.setattr(
        accept_merges,
        "observe_merged",
        lambda task, required, _s: attempt_finish.PullRequests(
            frozenset(required), dict.fromkeys(required, MERGE_SHA)
        ),
    )
    monkeypatch.setenv("OPENCODE_SESSION_ID", first.sid)
    table[os.getpid()] = Process(first.server_pid, STAMP, "slimemold")
    attempt_pulls.claim_pull(first.directory, ("owner/widgets", 12), POLL_SETTINGS, first.call)

    with transaction(first.directory, initialize=False) as db:
        db.execute(attempt_opencode.RETIREMENTS_SCHEMA)
        db.execute(
            "INSERT INTO attempt_opencode_retirements "
            "(attempt_id, receipt, session, failed, launch, requested_at) "
            "VALUES (?, ?, NULL, 1, '[]', 1700000000)",
            (first.attempt, "1" * 32),
        )
    monkeypatch.setenv("OPENCODE_SESSION_ID", second.sid)
    table[os.getpid()] = Process(second.server_pid, STAMP, "slimemold")
    with pytest.raises(ValueError, match=f"retire or drop attempt {first.attempt} first"):
        attempt_pulls.claim_pull(first.directory, ("owner/widgets", 12), POLL_SETTINGS, second.call)

    with transaction(first.directory, initialize=False) as db:
        db.execute(
            "UPDATE attempt_opencode_retirements SET failed=0, session=? WHERE attempt_id=?",
            (first.sid, first.attempt),
        )
        db.execute(attempt_opencode.ACCEPTANCES_SCHEMA)
        db.execute(
            "INSERT INTO attempt_opencode_acceptances VALUES (?, 'lead', 1700000000, 'merged', '{}')",
            (first.attempt,),
        )
    with pytest.raises(ValueError, match="already accepted and cannot be transferred"):
        attempt_pulls.claim_pull(first.directory, ("owner/widgets", 12), POLL_SETTINGS, second.call)

    with transaction(first.directory, initialize=False) as db:
        db.execute("DELETE FROM attempt_opencode_acceptances WHERE attempt_id=?", (first.attempt,))
    task, created = attempt_pulls.claim_pull(
        first.directory, ("owner/widgets", 12), POLL_SETTINGS, second.call
    )
    assert (task.attempt_id, created) == (second.attempt, True)

    config = first.directory / "poll.toml"
    config.write_text(
        'dev = "dev-bot"\nmaintainer = "maint"\nalerts_room = "alerts"\n'
        '[repo."owner/widgets"]\nlead = "lead"\nreview = "author"\n'
    )
    assert (
        accept_merges.accept_merges(
            first.directory, second.attempt, [PR_URL], lambda: "lead", config
        )
        > 0
    )
    receipt = attempt_finish.finish_attempt(
        first.directory,
        attempt_finish.FinishReport("merged", "done", {PR_URL: MERGE_SHA}),
        second.call,
        attempt_finish.StoredObservation(attempt_accept.observe_merged_acceptance),
    )
    assert receipt


def test_cleanup_socket_requires_private_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sock_dir = tmp_path / "rt"
    sock_dir.mkdir()
    sock_dir.chmod(0o755)
    sock = sock_dir / "opencode-test.tmux"
    source = (1, 42)
    witness = attempt_opencode.TerminalWitness(
        sock, source, STAMP_US, STAMP_US, b"$0", b"%0", "spore-" + "a" * 32
    )
    unlinked: list[Path] = []
    monkeypatch.setattr(opencode_control, "socket_id", lambda p: source if p == sock else None)
    monkeypatch.setattr(Path, "unlink", lambda self, missing_ok=False: unlinked.append(self))

    opencode_control.cleanup_socket(witness)
    assert unlinked == []

    sock_dir.chmod(0o700)
    opencode_control.cleanup_socket(witness)
    assert unlinked == [sock]


def _assert_mixed_store_contracts(
    db: sqlite3.Connection,
    oc_attempt: str,
    oc_retired_attempt: str,
    pi_attempt: str,
    pi_sid: str,
) -> None:
    assert db.execute("PRAGMA user_version").fetchone() == (1,)
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    assert {
        name: [row[1] for row in db.execute(f"PRAGMA table_info({name})")]
        for name in (
            "requests",
            "attempts",
            "attempt_pulls",
            "attempt_drops",
            "attempt_opencode",
        )
    } == {
        "requests": ["project", "task", "lead", "profile", "brief", "receipt"],
        "attempts": ["receipt", "attempt_id"],
        "attempt_pulls": ["repo", "number", "attempt_id"],
        "attempt_drops": ["attempt_id", "decision", "reason"],
        "attempt_opencode": [
            "attempt_id",
            "cwd",
            "deadline",
            "challenge",
            "tmux_pid",
            "tmux_started_at",
            "pane_pid",
            "pane_started_at",
            "pid",
            "started_at",
            "session",
            "message_id",
            "delivered",
            "answered",
            "failure",
        ],
    }
    assert db.execute("SELECT harness FROM attempt_launches").fetchall() == [("pi",)]
    assert db.execute("SELECT session FROM attempt_readiness").fetchall() == [(pi_sid,)]
    assert db.execute("SELECT role FROM attempt_processes").fetchall() == [("pi",)]
    assert db.execute("SELECT harness FROM attempt_starts").fetchall() == []
    assert db.execute("SELECT role FROM attempt_roots").fetchall() == []
    with pytest.raises(sqlite3.IntegrityError, match="already accepted"):
        db.execute("INSERT INTO attempt_pulls VALUES ('owner/widgets', 76, ?)", (oc_attempt,))
    with pytest.raises(sqlite3.IntegrityError, match="retirement request"):
        db.execute(
            "INSERT INTO attempt_pulls VALUES ('owner/widgets', 77, ?)", (oc_retired_attempt,)
        )
    with pytest.raises(sqlite3.IntegrityError, match="already finished"):
        db.execute(
            "INSERT INTO attempt_drops VALUES (?, ?, ?)",
            (oc_attempt, "e" * 32, "late rollback drop"),
        )
    db.execute("INSERT INTO attempt_pulls VALUES ('owner/widgets', 78, ?)", (pi_attempt,))
    rec_attempts, rec_issues = recorded_sessions.read_attempts(db)
    assert rec_issues == []
    by_task = {item.spore.task: item for item in rec_attempts}
    assert [
        (by_task[t].spore.outcome, by_task[t].ended is not None)
        for t in ("oc-done", "oc-retired", "oc-failed", "after-rollback")
    ] == [
        ("accepted", True),
        ("open", True),
        ("open", True),
        ("dropped", False),
    ]


def test_mixed_store_keeps_schema_user_version_and_existing_table_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_dir = tmp_path / "clock"
    table: dict[int, Process] = {1: Process(0, STAMP, "/init")}
    birth_map: dict[int, int] = {}
    _patch_env(monkeypatch, table, birth_map)
    oc = OpenCodeWorker(
        store_dir, monkeypatch, task="oc-done", base_pid=10, table=table, birth_map=birth_map
    )
    oc_retired = OpenCodeWorker(
        store_dir, monkeypatch, task="oc-retired", base_pid=50, table=table, birth_map=birth_map
    )
    oc_failed = OpenCodeWorker(
        store_dir, monkeypatch, task="oc-failed", base_pid=70, table=table, birth_map=birth_map
    )
    sources = {w.sock: w.source for w in (oc, oc_retired, oc_failed)}
    orig_lstat = Path.lstat
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda path: (
            SimpleNamespace(st_mode=0o140600, st_dev=sources[path][0], st_ino=sources[path][1])
            if path in sources
            else orig_lstat(path)
        ),
    )
    oc.start_ready()
    attempt_accept.accept_diagnosis(
        oc.directory, oc.attempt, [["f1", "ok", "src:1"]], lambda: "lead"
    )
    monkeypatch.setenv("OPENCODE_SESSION_ID", oc.sid)
    table[os.getpid()] = Process(oc.server_pid, STAMP, "slimemold")
    receipt = attempt_finish.finish_attempt(
        oc.directory,
        attempt_finish.FinishReport("diagnosed", "done", {"f1": "ok"}),
        oc.call,
        attempt_finish.StoredObservation(attempt_accept.observe_diagnosis),
    )
    oc.remove_processes()
    assert attempt_shutdown.close_spore(oc.directory, receipt, lambda: "lead") == "exited"

    oc_retired.start_ready()
    oc_retired.remove_processes()
    table[os.getpid()] = Process(1, STAMP, "slimemold")
    assert (
        attempt_retire.retire(oc_retired.directory, oc_retired.attempt, lambda: "lead").state
        == "exited"
    )

    attempt_start.advance_startup(
        oc_failed.directory,
        oc_failed.receipt,
        oc_failed.launcher,
        lambda *_: {"protocol": 1, "sessions": [], "problems": []},
        deadline=oc_failed.deadline,
        lead="lead",
        origin_call=lambda *_: pytest.fail("unexpected origin"),
    )
    attempt_readiness.record_start_failure(oc_failed.directory, oc_failed.attempt, "boom")
    oc_failed.remove_processes()
    assert (
        attempt_retire.retire(oc_failed.directory, oc_failed.attempt, lambda: "lead").state
        == "exited"
    )

    pi_worker = Worker(store_dir, "pi", monkeypatch, first_process=(90, STAMP))
    pi_worker.check()
    pi_worker.answer()

    after_att = begin_attempt(
        store_dir,
        record_request(store_dir, Request("widgets", "after-rollback", "lead", "worker", "hello")),
    )
    attempt_drop.record_drop(store_dir, after_att.id, "withdrawn", lambda: "lead")

    with transaction(store_dir, initialize=False) as db:
        _assert_mixed_store_contracts(
            db, oc.attempt, oc_retired.attempt, pi_worker.attempt, pi_worker.sid
        )

    snap = attempt_snapshot.read_snapshot(store_dir)
    assert snap is not None
    assert len(snap["attempts"]) == 5
    outcomes = {
        r["task"]: r["outcome"] for r in spore_list.list_dispatches(store_dir)["dispatches"]
    }
    assert outcomes == {
        "oc-done": "diagnosed",
        "oc-retired": "retired",
        "oc-failed": "failed",
        "work": "ready",
        "after-rollback": "dropped",
    }


def _claim_close_submitting(directory: Path, receipt: str) -> None:
    with transaction(directory, initialize=False) as db:
        assert (
            db.execute(
                "UPDATE attempt_opencode_shutdowns SET submission='submitting' "
                "WHERE finish_receipt=? AND submission='pending'",
                (receipt,),
            ).rowcount
            == 1
        )


def test_concurrent_close_does_not_clobber_active_claim(
    oc_pair: tuple[OpenCodeWorker, OpenCodeWorker, dict[int, Process], dict[int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second, table, _ = oc_pair
    for worker in (first, second):
        worker.start_ready()
        attempt_accept.accept_diagnosis(
            worker.directory, worker.attempt, [["f1", "ok", "src:1"]], lambda: "lead"
        )

    monkeypatch.setenv("OPENCODE_SESSION_ID", first.sid)
    table[os.getpid()] = Process(first.server_pid, STAMP, "slimemold")
    r1 = attempt_finish.finish_attempt(
        first.directory,
        attempt_finish.FinishReport("diagnosed", "done", {"f1": "ok"}),
        first.call,
        attempt_finish.StoredObservation(attempt_accept.observe_diagnosis),
    )
    calls = 0

    def losing_claim_quit(*_a: object, claim: object, **_k: object) -> opencode_control.QuitOutcome:
        nonlocal calls
        calls += 1
        assert callable(claim)
        _claim_close_submitting(first.directory, r1)
        reason = claim()
        assert reason == "another controller is already closing this worker"
        return opencode_control.QuitOutcome(reason, exit_started=False)

    refusals: list[str] = []
    monkeypatch.setattr(opencode_control, "request_quit", losing_claim_quit)
    assert (
        attempt_shutdown.close_spore(
            first.directory, r1, lambda: "lead", on_refusal=refusals.append
        )
        == "accepted"
    )
    assert calls == 1
    assert refusals == ["another controller is already closing this worker"]
    with transaction(first.directory, initialize=False, read_only=True) as db:
        assert db.execute(
            "SELECT submission FROM attempt_opencode_shutdowns WHERE finish_receipt=?", (r1,)
        ).fetchone() == ("submitting",)
    with transaction(first.directory, initialize=False) as db:
        db.execute(
            "UPDATE attempt_opencode_shutdowns SET submission='submitted' "
            "WHERE finish_receipt=? AND submission='submitting'",
            (r1,),
        )
    assert attempt_shutdown.close_spore(first.directory, r1, lambda: "lead") == "accepted"
    assert calls == 1

    monkeypatch.setenv("OPENCODE_SESSION_ID", second.sid)
    table[os.getpid()] = Process(second.server_pid, STAMP, "slimemold")
    r2 = attempt_finish.finish_attempt(
        second.directory,
        attempt_finish.FinishReport("diagnosed", "done", {"f1": "ok"}),
        second.call,
        attempt_finish.StoredObservation(attempt_accept.observe_diagnosis),
    )

    def refused_before_claim_quit(*_a: object, **_k: object) -> opencode_control.QuitOutcome:
        _claim_close_submitting(second.directory, r2)
        return opencode_control.QuitOutcome("busy", exit_started=False)

    monkeypatch.setattr(opencode_control, "request_quit", refused_before_claim_quit)
    assert attempt_shutdown.close_spore(second.directory, r2, lambda: "lead") == "accepted"
    with transaction(second.directory, initialize=False, read_only=True) as db:
        assert db.execute(
            "SELECT submission FROM attempt_opencode_shutdowns WHERE finish_receipt=?", (r2,)
        ).fetchone() == ("submitting",)


def _claim_retire_submitting(directory: Path, attempt: str, queued_at: int) -> None:
    with transaction(directory, initialize=False) as db:
        assert (
            db.execute(
                "UPDATE attempt_opencode_retirements SET submission='submitting', queued_at=? "
                "WHERE attempt_id=? AND submission='pending'",
                (queued_at, attempt),
            ).rowcount
            == 1
        )


def test_concurrent_retire_does_not_clobber_active_claim(
    oc_pair: tuple[OpenCodeWorker, OpenCodeWorker, dict[int, Process], dict[int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second, _, _ = oc_pair
    first.start_ready()
    second.start_ready()
    claimed_at = int(time.time())
    calls = 0

    def losing_claim_quit(*_a: object, claim: object, **_k: object) -> opencode_control.QuitOutcome:
        nonlocal calls
        calls += 1
        assert callable(claim)
        _claim_retire_submitting(first.directory, first.attempt, claimed_at)
        reason = claim()
        assert reason == "another controller is already retiring this worker"
        return opencode_control.QuitOutcome(reason, exit_started=False)

    refusals: list[str] = []
    monkeypatch.setattr(opencode_control, "request_quit", losing_claim_quit)
    retired = attempt_retire.retire(
        first.directory, first.attempt, lambda: "lead", on_refusal=refusals.append
    )
    assert calls == 1
    assert retired.state == "accepted"
    assert retired.queued_at == claimed_at
    assert refusals == ["another controller is already retiring this worker"]
    with transaction(first.directory, initialize=False, read_only=True) as db:
        assert db.execute(
            "SELECT submission, queued_at FROM attempt_opencode_retirements WHERE attempt_id=?",
            (first.attempt,),
        ).fetchone() == ("submitting", claimed_at)
    with transaction(first.directory, initialize=False) as db:
        db.execute(
            "UPDATE attempt_opencode_retirements SET submission='submitted' "
            "WHERE attempt_id=? AND submission='submitting'",
            (first.attempt,),
        )
    assert attempt_retire.retire(first.directory, first.attempt, lambda: "lead").state == "accepted"
    assert calls == 1

    def refused_before_claim_quit(*_a: object, **_k: object) -> opencode_control.QuitOutcome:
        _claim_retire_submitting(second.directory, second.attempt, claimed_at + 1)
        return opencode_control.QuitOutcome("busy", exit_started=False)

    monkeypatch.setattr(opencode_control, "request_quit", refused_before_claim_quit)
    retired2 = attempt_retire.retire(second.directory, second.attempt, lambda: "lead")
    assert retired2.state == "accepted"
    assert retired2.queued_at == claimed_at + 1
    with transaction(second.directory, initialize=False, read_only=True) as db:
        assert db.execute(
            "SELECT submission, queued_at FROM attempt_opencode_retirements WHERE attempt_id=?",
            (second.attempt,),
        ).fetchone() == ("submitting", claimed_at + 1)


def test_empty_opencode_prompt_rejects_multiline_drafts_and_ambiguous_layouts(
    oc_pair: tuple[OpenCodeWorker, OpenCodeWorker, dict[int, Process], dict[int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = IDLE_SCREEN.split(b"\n")
    bar, mode, border, status = base[2], base[3], base[4], base[5]
    draft_ending_blank = b"\n".join([*base[:2], bar + b"draft", bar, mode, border, status])
    cases = [
        ("draft_one_blank", draft_ending_blank, b"5|3|1\n"),
        (
            "draft_two_blanks",
            b"\n".join([*base[:2], bar + b"draft", bar, bar, mode, border, status]),
            b"5|4|1\n",
        ),
        (
            "text_above_cursor",
            b"\n".join([b"", bar + b"earlier", bar, bar, mode, border, status]),
            b"5|3|1\n",
        ),
        (
            "no_top_boundary",
            b"\n".join([bar, bar, mode, border, status]),
            b"5|1|1\n",
        ),
        (
            "no_blank_above_cursor",
            b"\n".join([b"", bar, mode, border, status]),
            b"5|1|1\n",
        ),
        (
            "draft_below_cursor",
            b"\n".join([b"", bar, bar, bar + b"draft", mode, border, status]),
            b"5|2|1\n",
        ),
        (
            "draft_without_mode_line",
            b"\n".join([b"", bar, bar, bar + b"draft", border, status]),
            b"5|2|1\n",
        ),
        (
            "missing_mode_line",
            b"\n".join([b"", bar, bar, border, status]),
            b"5|2|1\n",
        ),
        (
            "blank_between_mode_and_border",
            b"\n".join([b"", bar, bar, mode, bar, border, status]),
            b"5|2|1\n",
        ),
    ]
    for label, screen, cursor in cases:
        assert opencode_control.empty_opencode_prompt(screen, cursor) is None, label

    empty_tall = b"\n".join([b"", bar, bar, bar, mode, border, status])
    assert opencode_control.empty_opencode_prompt(empty_tall, b"5|2|1\n") == 2

    first, _, _, _ = oc_pair
    first.start_ready()
    with transaction(first.directory, initialize=False, read_only=True) as db:
        start = attempt_opencode.stored(db, first.attempt)
        witness = attempt_opencode.stored_witness(db, first.attempt)
    assert start is not None and witness is not None
    sent: list[str] = []
    started = False

    def mark() -> None:
        nonlocal started
        started = True

    control = Mock()
    control.query.side_effect = [
        subprocess.CompletedProcess((), 0, draft_ending_blank, b""),
        subprocess.CompletedProcess((), 0, b"5|3|1\n", b""),
    ]
    monkeypatch.setattr(opencode_control, "_require_owned", lambda *_a: None)
    monkeypatch.setattr(
        opencode_control, "_send_key", lambda _s, _w, _c, key, **_k: sent.append(key)
    )
    with pytest.raises(Refused, match="prompt"):
        opencode_control.send_quit(
            start,
            witness,
            control,
            time.monotonic() + 5,
            mode="idle",
            busy=lambda: None,
            claim=lambda: None,
            mark_sending=mark,
        )
    assert not started and not sent


def test_failed_start_retirement_exit_conflict(
    oc_pair: tuple[OpenCodeWorker, OpenCodeWorker, dict[int, Process], dict[int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, _, table, _ = oc_pair
    attempt_start.advance_startup(
        first.directory,
        first.receipt,
        first.launcher,
        lambda *_: {"protocol": 1, "sessions": [], "problems": []},
        deadline=first.deadline,
        lead="lead",
        origin_call=lambda *_: pytest.fail("unexpected origin"),
    )
    attempt_readiness.record_start_failure(first.directory, first.attempt, "failed before server")
    table[os.getpid()] = Process(1, STAMP, "slimemold")
    monkeypatch.setattr(
        opencode_control,
        "request_quit",
        lambda *_a, **_k: opencode_control.QuitOutcome("still running", exit_started=False),
    )
    retired = attempt_retire.retire(first.directory, first.attempt, lambda: "lead", env={})
    assert retired.state == "requested"
    with transaction(first.directory, initialize=False) as db:
        db.execute(
            "UPDATE attempt_opencode_retirements SET exited_at=? WHERE attempt_id=?",
            (int(time.time()), first.attempt),
        )
    snap = attempt_snapshot.read_snapshot(first.directory)
    assert snap is not None
    row = next(item for item in snap["attempts"] if item["attempt"] == first.attempt)
    assert row["failed_start_retirement"] == "exited"
    report = classify([], {}, table, int(time.time()), attempts=snap["attempts"])
    assert report["issues"] == ["dispatch_exit_conflict"]
    assert report["findings"] == []


def _install_fake_quit_control(
    monkeypatch: pytest.MonkeyPatch,
    sends: list[str],
    replies: list[tuple[bool, bytes] | Exception],
) -> None:
    monkeypatch.setattr(opencode_control, "EXIT_SECONDS", 0.0)
    monkeypatch.setattr(opencode_control, "CTRL_C_PAUSE_SECONDS", 0.0)
    monkeypatch.setattr(opencode_control, "_require_owned", lambda *_a: None)
    monkeypatch.setattr(opencode_control, "_require_prompt", lambda *_a: 2)
    monkeypatch.setattr(opencode_control, "opencode_busy_reason", lambda *_a, **_k: None)
    monkeypatch.setattr(opencode_control, "require_private_directory", lambda _info: None)

    class FakeControl:
        def send(self, command: str) -> None:
            sends.append(command)

        def reply(self) -> tuple[bool, bytes]:
            item = replies.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    @contextmanager
    def fake_connect(*_a: object) -> Iterator[FakeControl]:
        yield FakeControl()

    monkeypatch.setattr(opencode_control, "connect", fake_connect)


def test_first_key_tmux_refusal_releases_claim_while_lost_reply_keeps_it(
    oc_pair: tuple[OpenCodeWorker, OpenCodeWorker, dict[int, Process], dict[int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second, table, _ = oc_pair
    first.start_ready()
    second.start_ready()
    table[os.getpid()] = Process(1, STAMP, "slimemold")
    sends: list[str] = []
    replies: list[tuple[bool, bytes] | Exception] = [
        (True, b"refused|2|0|1|1|1\n"),
        (True, b"requested\n"),
    ]
    _install_fake_quit_control(monkeypatch, sends, replies)

    refusals: list[str] = []
    first_try = attempt_retire.retire(
        first.directory, first.attempt, lambda: "lead", env={}, on_refusal=refusals.append
    )
    assert first_try.state == "requested"
    assert first_try.queued_at is None
    assert len(sends) == 1
    assert any("detach" in item for item in refusals)
    with transaction(first.directory, initialize=False, read_only=True) as db:
        assert db.execute(
            "SELECT submission, queued_at FROM attempt_opencode_retirements WHERE attempt_id=?",
            (first.attempt,),
        ).fetchone() == ("pending", None)
    second_try = attempt_retire.retire(first.directory, first.attempt, lambda: "lead", env={})
    assert second_try.state == "accepted"
    assert second_try.queued_at is not None
    assert len(sends) == 2
    with transaction(first.directory, initialize=False, read_only=True) as db:
        assert db.execute(
            "SELECT submission FROM attempt_opencode_retirements WHERE attempt_id=?",
            (first.attempt,),
        ).fetchone() == ("submitted",)

    sends.clear()
    replies[:] = [OSError("broken pipe")]
    lost = attempt_retire.retire(second.directory, second.attempt, lambda: "lead", env={})
    assert lost.state == "accepted"
    assert len(sends) == 1
    with transaction(second.directory, initialize=False, read_only=True) as db:
        assert db.execute(
            "SELECT submission FROM attempt_opencode_retirements WHERE attempt_id=?",
            (second.attempt,),
        ).fetchone() == ("submitted",)
    assert (
        attempt_retire.retire(second.directory, second.attempt, lambda: "lead", env={}).state
        == "accepted"
    )
    assert len(sends) == 1


def test_second_ctrl_c_tmux_refusal_keeps_claim(
    oc_pair: tuple[OpenCodeWorker, OpenCodeWorker, dict[int, Process], dict[int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, _, table, birth_map = oc_pair
    table[os.getpid()] = Process(1, STAMP, "slimemold")
    sends: list[str] = []
    replies: list[tuple[bool, bytes] | Exception] = [
        (True, b"pressed\n"),
        (True, b"refused|2|0|1|1|1\n"),
    ]
    _install_fake_quit_control(monkeypatch, sends, replies)
    failed_worker = OpenCodeWorker(
        first.directory,
        monkeypatch,
        task="failed-2nd",
        base_pid=90,
        table=table,
        birth_map=birth_map,
    )
    orig_lstat = Path.lstat
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda path: (
            SimpleNamespace(
                st_mode=0o140600, st_dev=failed_worker.source[0], st_ino=failed_worker.source[1]
            )
            if path == failed_worker.sock
            else orig_lstat(path)
        ),
    )
    attempt_start.advance_startup(
        failed_worker.directory,
        failed_worker.receipt,
        failed_worker.launcher,
        lambda *_: {"protocol": 1, "sessions": [], "problems": []},
        deadline=failed_worker.deadline,
        lead="lead",
        origin_call=lambda *_: pytest.fail("unexpected origin"),
    )
    attempt_readiness.record_start_failure(failed_worker.directory, failed_worker.attempt, "boom")
    second_refusals: list[str] = []
    failed_ret = attempt_retire.retire(
        failed_worker.directory,
        failed_worker.attempt,
        lambda: "lead",
        env={},
        on_refusal=second_refusals.append,
    )
    assert failed_ret.state == "accepted"
    assert len(sends) == 2
    assert any("first Ctrl-C was sent" in item for item in second_refusals)
    with transaction(failed_worker.directory, initialize=False, read_only=True) as db:
        assert db.execute(
            "SELECT submission FROM attempt_opencode_retirements WHERE attempt_id=?",
            (failed_worker.attempt,),
        ).fetchone() == ("submitting",)
    assert (
        attempt_retire.retire(
            failed_worker.directory, failed_worker.attempt, lambda: "lead", env={}
        ).state
        == "accepted"
    )
    assert len(sends) == 2
