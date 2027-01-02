import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest

from fixtures.dispatch_fixture import STAMP, Worker, finish_worker, ready_worker, request_shutdown
from slimemold import cli
from slimemold.adapters.codex import codex_dispatch
from slimemold.adapters.codex import codex_host as host
from slimemold.commands import common as _cmd_common
from slimemold.reviews import github, poll_worker
from slimemold.reviews.poll import Repo, Settings
from slimemold.reviews.poll_memory import Notice
from slimemold.runtime.bindings import binding_store
from slimemold.runtime.launch_records import AGENT, LAUNCH
from slimemold.runtime.self_exit import Process
from slimemold.scheduler.clock_io import JSON
from slimemold.spores import (
    accept_merges,
    attempt_accept,
    attempt_exit,
    attempt_pulls,
    attempt_retire,
    attempt_shutdown,
    attempt_snapshot,
    failed_start,
)
from slimemold.spores.attempt_finish import (
    Completion,
    Dropped,
    FinishReport,
    PullRequests,
    Task,
    finish_attempt,
)
from slimemold.spores.attempt_members import PinnedLaunch, ProcessPin
from slimemold.spores.attempt_start import ROOTS, STARTS
from slimemold.spores.dispatch import NAME, transaction
from slimemold.spores.dispatch_observation import read_report

SERVER_OWNER, SERVER, TERMINAL_OWNER, TERMINAL = 10, 11, 20, 21

SPORE_WITH_SNAPSHOT = """
import json, os, sys
from datetime import datetime
from slimemold.spores import attempt_exit, failed_start
from slimemold import cli
from slimemold.commands import common
from slimemold.runtime.self_exit import Process

parent = int(sys.argv[1])
table = {pid: Process(ppid, datetime.fromisoformat(start), exe)
         for pid, ppid, start, exe in json.load(sys.stdin)}
table[os.getpid()] = Process(parent, table[parent].start, 'slimemold')
common.processes = lambda: table
attempt_exit.processes = lambda *, timeout=3: table if sys.argv[2] != 'partial' else {1: table[1]}
failed_start._verify_uid_and_birth = lambda gen: (
    ('live', None)
    if gen.pid in table and int(table[gen.pid].start.timestamp()) == gen.started_at
    else ('gone', None)
)
os.kill = lambda _pid, _sig: None
raise SystemExit(cli.main(sys.argv[3:]))
"""


@dataclass
class Case:
    worker: Worker
    launch: host.Launch
    child: Mock
    native: Mock
    transport: Mock
    finish_receipt: str | None = None

    @property
    def receipt(self) -> str:
        assert self.finish_receipt is not None
        return self.finish_receipt

    @contextmanager
    def registered(self) -> Iterator[socket.socket]:
        ui, peer = socket.socketpair()
        with ui, peer:
            ui.settimeout(2)
            self.launch.register(peer, TERMINAL)
            assert ui.recv(128) == b"paired\n"
            yield ui

    def poll(self) -> None:
        assert self.launch.terminal and self.launch.terminal.dispatch
        self.launch.poll_shutdown()


@pytest.fixture
def case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Case:
    return codex_case(tmp_path, monkeypatch, finished=True)


@pytest.fixture
def unfinished(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Case:
    return codex_case(tmp_path, monkeypatch, finished=False)


def codex_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, finished: bool) -> Case:
    directory = tmp_path / "slimemold/clock"
    worker = Worker(directory, "codex", monkeypatch)
    token = worker.attempt[:8]
    path = tmp_path / f"codex-worker-{token}.sock"
    env = {AGENT: "worker", LAUNCH: token, "XDG_STATE_HOME": str(tmp_path)}
    with transaction(directory, initialize=False) as db:
        db.execute(STARTS)
        db.execute(ROOTS)
        db.execute(
            "INSERT INTO attempt_starts VALUES (?, 'worker','codex',?)", (worker.attempt, token)
        )
        db.executemany(
            "INSERT INTO attempt_roots VALUES (?,?,?,?)",
            [
                (worker.attempt, "codex-server", SERVER_OWNER, int(STAMP.timestamp())),
                (worker.attempt, "codex-terminal", TERMINAL_OWNER, int(STAMP.timestamp())),
            ],
        )
    db_path = binding_store(env)
    db_path.parent.mkdir()
    with closing(sqlite3.connect(db_path)) as db, db:
        db.executescript(
            "CREATE TABLE meta(key,value); INSERT INTO meta VALUES('schema_version','3');"
            "CREATE TABLE bindings(agent,harness,state,session_id,app_server_pid,"
            "app_server_socket,tmux_target,pid,process_started_at);"
        )
    db_path.chmod(0o600)
    receipt = finish_worker(worker, monkeypatch) if finished else None
    if not finished:
        ready_worker(worker, monkeypatch)
    monkeypatch.setattr(host, "os", SimpleNamespace(getpid=lambda: SERVER_OWNER))
    monkeypatch.setattr(host, "processes", lambda **_: dict(worker.table))
    monkeypatch.setattr(host, "peer_pid", lambda _: TERMINAL_OWNER)
    monkeypatch.setattr(attempt_shutdown, "getpid", lambda: SERVER_OWNER)
    transport = Mock(side_effect=lambda p, s, **_: (p, s) == (TERMINAL, SERVER))
    monkeypatch.setattr(host, "connected_terminal", transport)

    @contextmanager
    def watch(pids: tuple[int, ...]) -> Iterator[Callable[[], bool]]:
        original = {pid: worker.table[pid] for pid in pids}
        yield lambda: any(worker.table.get(pid) != p for pid, p in original.items())

    monkeypatch.setattr(host, "watch_exits", watch)

    def native_session(
        args: tuple[str, ...], env: Mapping[str, str], remaining: Callable[[], float]
    ) -> JSON:
        assert args == ("hooklinesinker", "sessions", "--json")
        assert env == {"XDG_STATE_HOME": str(tmp_path)}
        assert 0 < remaining() <= host.SHUTDOWN_BUDGET
        with transaction(directory, initialize=False, exclusive=True, timeout=0):
            return worker.call(args)

    native = Mock(side_effect=native_session)
    monkeypatch.setattr(codex_dispatch, "read_report", native)
    child = Mock(spec=subprocess.Popen, pid=SERVER, returncode=None)
    child.poll.side_effect = lambda: child.returncode
    launch = host.Launch(child, path, db_path, env, codex_dispatch.dispatch_host(path, env))
    return Case(worker, launch, child, native, transport, receipt)


def bind_lead(case: Case, pid: int, name: str) -> None:
    case.worker.table[pid] = Process(1, STAMP, "fixture lead")
    with closing(sqlite3.connect(case.launch.db)) as db, db:
        db.execute(
            "INSERT INTO bindings(agent,harness,state,session_id,pid,process_started_at) "
            "VALUES (?,'pi','live',?,?,?)",
            (name, f"{name}-{pid}", pid, STAMP.isoformat()),
        )


def invoke_close(case: Case, parent: int, receipt: str) -> subprocess.CompletedProcess[str]:
    return invoke_spore(case, parent, "close", receipt)


def invoke_spore(
    case: Case,
    parent: int,
    *args: str,
    partial: bool = False,
    state_root: Path | None = None,
    tools: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    snapshot = [
        (pid, p.parent, p.start.isoformat(), p.executable) for pid, p in case.worker.table.items()
    ]
    root = str(state_root) if state_root is not None else case.launch.env["XDG_STATE_HOME"]
    runtime = Path(case.launch.env["XDG_STATE_HOME"]) / "bellhop-runtime"
    runtime.mkdir(mode=0o700, exist_ok=True)
    runtime.chmod(0o700)
    snapshot_kind = "partial" if partial else "complete"
    return subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            SPORE_WITH_SNAPSHOT,
            str(parent),
            snapshot_kind,
            "spore",
            *args,
        ],
        env={
            "HOME": root,
            "PATH": os.defpath if tools is None else f"{tools}{os.pathsep}{os.defpath}",
            "XDG_STATE_HOME": root,
            "XDG_CONFIG_HOME": root,
            "XDG_DATA_HOME": root,
            "BELLHOP_RUNTIME_DIR": str(runtime),
        },
        input=json.dumps(snapshot),
        capture_output=True,
        check=False,
        text=True,
        timeout=8,
    )


def retirement_reply(case: Case, parent: int, state: str, *, queued: bool = False) -> str:
    reply = invoke_spore(case, parent, "retire", case.worker.attempt)
    assert reply.returncode == 0, reply.stderr
    body = json.loads(reply.stdout)
    receipt = body["receipt"]
    assert UUID(receipt).hex == receipt
    assert body == {
        "attempt": case.worker.attempt,
        "receipt": receipt,
        "state": state,
        "queued": queued,
    }
    if state == "requested":
        assert "A host-queued close requires retirement support" in reply.stderr
    return str(receipt)


def test_retire_recovers_request_queue_and_independent_exit_after_lost_replies(
    unfinished: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = unfinished
    directory = case.worker.directory
    table = case.worker.table
    neighbor = Worker(directory, "codex", monkeypatch, task="other", first_process=(70, STAMP))
    neighbor_pins = {pid: p for pid, p in neighbor.table.items() if pid not in table}
    table.update(neighbor_pins)
    bind_lead(case, 50, "lead")
    first = retirement_reply(case, 50, "requested")
    refused_drop = invoke_spore(case, 50, "drop", case.worker.attempt, "--reason", "Fixture")
    assert refused_drop.returncode == 1
    assert "this attempt has a retirement request" in refused_drop.stderr
    with transaction(directory, initialize=False, read_only=True) as db:
        assert attempt_shutdown.pending(db, SERVER_OWNER) == []
        assert attempt_shutdown.pending(db, 70, include_retirements=True) == []
    with closing(sqlite3.connect(case.launch.db)) as db, db:
        db.execute("UPDATE bindings SET state='ended' WHERE agent='lead'")
    del table[50]
    bind_lead(case, 51, "lead")
    assert retirement_reply(case, 51, "requested") == first
    forged = invoke_close(case, 51, first)
    assert forged.returncode == 1 and "unknown dispatch finish receipt" in forged.stderr

    with case.registered():
        case.poll()
        case.poll()
    case.child.send_signal.assert_called_once_with(signal.SIGHUP)
    assert retirement_reply(case, 51, "accepted", queued=True) == first
    del table[SERVER_OWNER], table[TERMINAL_OWNER], table[SERVER]
    assert retirement_reply(case, 51, "accepted", queued=True) == first
    del table[TERMINAL]
    table[SERVER] = Process(1, STAMP.replace(day=2), "unrelated reused pid")
    assert retirement_reply(case, 51, "exited", queued=True) == first
    assert retirement_reply(case, 51, "exited", queued=True) == first
    assert {pid: table[pid] for pid in neighbor_pins} == neighbor_pins

    with transaction(directory, initialize=False, read_only=True) as db:
        row = db.execute(
            "SELECT attempt_id, receipt, session, requested_at, queued_at, exited_at "
            "FROM attempt_retirements"
        ).fetchone()
        assert row[:3] == (case.worker.attempt, first, case.worker.sid)
        assert all(isinstance(stamp, int) and stamp > 0 for stamp in row[3:])
        assert db.execute(
            "SELECT (SELECT count(*) FROM attempt_finishes), "
            "(SELECT count(*) FROM attempt_drops), (SELECT count(*) FROM attempt_acceptances)"
        ).fetchone() == (0, 0, 0)


def test_retire_refuses_foreign_unknown_or_finished_attempts(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = case.worker.directory
    waiting = Worker(directory, "codex", monkeypatch, task="waiting", first_process=(90, STAMP))
    assert waiting.check().state == "waiting"
    bind_lead(case, 50, "lead")
    bind_lead(case, 60, "foreign")
    for lead, attempt, error in (
        (60, case.worker.attempt, "only the dispatching lead"),
        (50, waiting.attempt, "expected a ready dispatch attempt"),
        (50, uuid4().hex, "expected a ready dispatch attempt"),
        (50, case.worker.attempt, "already finished; use spore close"),
    ):
        refused = invoke_spore(case, lead, "retire", attempt)
        assert refused.returncode == 1
        assert error in refused.stderr
    with transaction(directory, initialize=False, read_only=True) as db:
        assert not attempt_pulls.exists(db, "attempt_retirements")
    assert json.loads(invoke_close(case, 50, case.receipt).stdout)["state"] == "requested"


@pytest.mark.parametrize("replacement", ["native-session", "process-generation"])
def test_retire_refuses_to_drain_replacements_and_does_not_infer_queue(
    unfinished: Case, replacement: str
) -> None:
    case = unfinished
    bind_lead(case, 50, "lead")
    first = retirement_reply(case, 50, "requested")
    table = case.worker.table
    with case.registered():
        if replacement == "native-session":
            case.worker.move_handle_to(str(uuid4()))
        else:
            table[SERVER] = Process(SERVER_OWNER, STAMP.replace(day=2), "reused")
        case.poll()
        assert retirement_reply(case, 50, "requested") == first
    case.child.send_signal.assert_not_called()
    for pid in (SERVER_OWNER, SERVER, TERMINAL_OWNER, TERMINAL):
        del table[pid]
    assert retirement_reply(case, 50, "exited", queued=False) == first


def test_retirement_rejects_mixed_store_roots(unfinished: Case, tmp_path: Path) -> None:
    case = unfinished
    bind_lead(case, 50, "lead")
    shadow = tmp_path / "shadow"
    fake = shadow / "bellhop" / case.launch.db.name
    fake.parent.mkdir(parents=True)
    shutil.copyfile(case.launch.db, fake)
    fake.chmod(0o600)
    (shadow / "slimemold").symlink_to(case.worker.directory.parent)
    refused = invoke_spore(case, 50, "retire", case.worker.attempt, state_root=shadow)
    assert refused.returncode == 1
    assert "dispatch state directory is not owner-controlled" in refused.stderr
    with transaction(case.worker.directory, initialize=False, read_only=True) as db:
        assert not attempt_pulls.exists(db, "attempt_retirements")


def test_retire_retries_lost_queue_commit_without_a_second_drain(unfinished: Case) -> None:
    case = unfinished
    directory = case.worker.directory
    bind_lead(case, 50, "lead")
    first = retirement_reply(case, 50, "requested")
    with transaction(directory, initialize=False) as db:
        db.execute("""
            CREATE TABLE lost_queue (
                attempt TEXT REFERENCES attempt_retirements(attempt_id) DEFERRABLE INITIALLY DEFERRED
            ) STRICT
        """)
        db.execute("""
            CREATE TRIGGER lose_queue AFTER UPDATE OF queued_at ON attempt_retirements BEGIN
                INSERT INTO lost_queue VALUES ('not-an-attempt');
            END
        """)
    with case.registered():
        case.poll()
        assert retirement_reply(case, 50, "requested") == first
        with transaction(directory, initialize=False) as db:
            db.execute("DROP TRIGGER lose_queue")
        case.poll()
        case.poll()
    case.child.send_signal.assert_called_once_with(signal.SIGHUP)
    assert retirement_reply(case, 50, "accepted", queued=True) == first


def test_retire_preserves_existing_acceptance_without_turning_it_into_finish(
    unfinished: Case,
) -> None:
    case = unfinished
    worker = case.worker
    bind_lead(case, 50, "lead")
    finding = [["finding", "fixture result", "fixture source"]]
    accepted = attempt_accept.accept_diagnosis(
        worker.directory, worker.attempt, finding, lambda: "lead"
    )
    retirement_reply(case, 50, "requested")
    assert (
        attempt_accept.accept_diagnosis(worker.directory, worker.attempt, finding, lambda: "lead")
        == accepted
    )
    with transaction(worker.directory, initialize=False, read_only=True) as db:
        assert db.execute("SELECT COUNT(*) FROM attempt_finishes").fetchone() == (0,)


def test_unobserved_exit_preserves_retirement_request(unfinished: Case) -> None:
    case = unfinished
    bind_lead(case, 50, "lead")
    partial = invoke_spore(case, 50, "retire", case.worker.attempt, partial=True)
    assert partial.returncode == 1 and "request saved; exit check failed" in partial.stderr
    assert "incomplete process snapshot" in partial.stderr
    saved = json.loads(partial.stdout)
    assert saved["state"] == "requested"
    with transaction(case.worker.directory, initialize=False, read_only=True) as db:
        receipt, observed = db.execute(
            "SELECT receipt,exited_at FROM attempt_retirements"
        ).fetchone()
    assert observed is None
    assert retirement_reply(case, 50, "requested") == saved["receipt"] == receipt


def test_exit_write_failure_reports_the_acknowledgment_observed_during_retry(
    unfinished: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = unfinished
    directory = case.worker.directory
    bind_lead(case, 50, "lead")
    first = retirement_reply(case, 50, "requested")
    with transaction(directory, initialize=False) as db:
        db.execute("""
            CREATE TABLE lost_exit (
                attempt TEXT REFERENCES attempt_retirements(attempt_id) DEFERRABLE INITIALLY DEFERRED
            ) STRICT
        """)
        db.execute("""
            CREATE TRIGGER lose_exit AFTER UPDATE OF exited_at ON attempt_retirements BEGIN
                INSERT INTO lost_exit VALUES ('not-an-attempt');
            END
        """)

    def observe(launch: PinnedLaunch) -> tuple[ProcessPin, ...]:
        with case.registered():
            case.poll()
        for pid in (SERVER_OWNER, SERVER, TERMINAL_OWNER, TERMINAL):
            del case.worker.table[pid]
        return attempt_exit.remaining_processes(launch)

    monkeypatch.setattr(attempt_retire, "remaining_processes", observe)
    with pytest.raises(attempt_retire.ExitUnverified, match="request saved") as error:
        attempt_retire.retire(directory, case.worker.attempt, lambda: "lead")
    current = error.value.retirement
    assert current.receipt == first and current.state == "accepted"
    with transaction(directory, initialize=False) as db:
        db.execute("DROP TRIGGER lose_exit")
    assert retirement_reply(case, 50, "exited", queued=True) == first


def test_retirement_first_refuses_a_finish_while_its_evidence_is_in_flight(
    unfinished: Case,
) -> None:
    case = unfinished
    worker = case.worker
    bind_lead(case, 50, "lead")
    report = FinishReport("dropped", "Fixture decision", {"decision": "decision"})

    def observe(task: Task) -> Completion:
        retirement_reply(case, 50, "requested")
        return Completion(task, Dropped(task.lead, "decision"))

    with pytest.raises(ValueError, match="this attempt has a retirement request"):
        finish_attempt(worker.directory, report, worker.call, observe)
    with transaction(worker.directory, initialize=False) as db:
        with pytest.raises(sqlite3.IntegrityError, match="this attempt has a retirement request"):
            db.execute(
                "INSERT INTO attempt_finishes VALUES (?,?,?)", (worker.attempt, uuid4().hex, "{}")
            )
        assert db.execute("SELECT count(*) FROM attempt_finishes").fetchone() == (0,)


def test_retirement_preserves_claims_and_refuses_new_claim_and_in_flight_acceptance(
    unfinished: Case, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = unfinished
    worker = case.worker
    directory = worker.directory
    bind_lead(case, 50, "lead")
    repo = Repo("example/project", "lead", (), "author", ())
    settings = Settings("dev", None, "maintainer", "alerts", {}, (repo,))
    url = f"https://github.com/{repo.slug}/pull/12"
    monkeypatch.setenv("GH_TOKEN_EXAMPLE", "fixture")
    github_evidence = Mock(return_value=("dev", "2026-01-02T00:00:00Z"))
    monkeypatch.setattr(github, "claim_evidence", github_evidence)
    task, added = attempt_pulls.claim_pull(directory, (repo.slug, 12), settings, worker.call)
    assert added
    notice = Notice("lead", "red", repo.slug, 12, "fixture check failed")
    assert poll_worker.route(attempt_snapshot.read_snapshot(directory), notice).to == "worker"
    config = tmp_path / "poll.toml"
    config.touch()
    monkeypatch.setattr(accept_merges, "scoped_settings", lambda _: (settings, (0, 0, 0)))

    def observe(candidate: Task, required: frozenset[str], _: Settings) -> PullRequests:
        assert candidate == task and required == {url}
        retirement_reply(case, 50, "requested")
        return PullRequests(required, {url: "a" * 40})

    monkeypatch.setattr(accept_merges, "observe_merged", observe)
    with pytest.raises(ValueError, match="this attempt has a retirement request"):
        accept_merges.accept_merges(directory, task.attempt_id, [url], lambda: "lead", config)
    with pytest.raises(ValueError, match="cannot claim another pull request"):
        attempt_pulls.claim_pull(directory, (repo.slug, 13), settings, worker.call)
    assert attempt_pulls.claim_pull(directory, (repo.slug, 12), settings, worker.call) == (
        task,
        False,
    )
    github_evidence.assert_called_once_with(repo.slug, 12, "fixture")
    snapshot = attempt_snapshot.read_snapshot(directory)
    assert snapshot is not None
    [row] = snapshot["attempts"]
    assert row["retirement"] == "requested"
    assert row["state"] == "live"
    assert poll_worker.route(snapshot, notice) == poll_worker.Route(
        "lead", "its holder has a retirement request"
    )
    del worker.table[SERVER_OWNER], worker.table[SERVER]
    del worker.table[TERMINAL_OWNER], worker.table[TERMINAL]
    retirement_reply(case, 50, "exited")
    exited = attempt_snapshot.read_snapshot(directory)
    assert exited is not None
    assert exited["attempts"][0]["retirement"] == "exited"
    assert exited["attempts"][0]["state"] == "live"
    assert poll_worker.route(exited, notice).to == "lead"
    with transaction(directory, initialize=False, read_only=True) as db:
        assert attempt_pulls.claimed_pulls(db, task) == {url}
        assert attempt_accept.prior_acceptance(db, task) is None


def test_retirement_first_refuses_claim_while_github_verification_is_in_flight(
    unfinished: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = unfinished
    worker = case.worker
    bind_lead(case, 50, "lead")
    repo = Repo("example/project", "lead", (), "author", ())
    settings = Settings("dev", None, "maintainer", "alerts", {}, (repo,))
    monkeypatch.setenv("GH_TOKEN_EXAMPLE", "fixture")

    def evidence(slug: str, number: int, token: str) -> tuple[str, str]:
        assert (slug, number, token) == (repo.slug, 12, "fixture")
        retirement_reply(case, 50, "requested")
        return "dev", "2026-01-02T00:00:00Z"

    monkeypatch.setattr(github, "claim_evidence", evidence)
    with pytest.raises(ValueError, match="this attempt has a retirement request"):
        attempt_pulls.claim_pull(worker.directory, (repo.slug, 12), settings, worker.call)
    with transaction(worker.directory, initialize=False, read_only=True) as db:
        assert attempt_pulls.pull_holder(db, repo.slug, 12) is None


def test_spore_close_recovers_the_original_receipt_after_a_lead_restart(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = case.worker.directory
    table = case.worker.table
    neighbor = Worker(directory, "codex", monkeypatch, task="neighbor", first_process=(70, STAMP))
    neighbor_receipt = finish_worker(neighbor, monkeypatch)
    witness = {pid: p for pid, p in neighbor.table.items() if pid not in table}
    table.update(witness)
    bind_lead(case, 50, "lead")

    def close(parent: int, state: str) -> None:
        reply = invoke_close(case, parent, case.receipt)
        assert reply.returncode == 0, reply.stderr
        assert json.loads(reply.stdout) == {"receipt": case.receipt, "state": state}

    close(50, "requested")
    with closing(sqlite3.connect(case.launch.db)) as db, db:
        db.execute("UPDATE bindings SET state='ended' WHERE agent='lead'")
    del table[50]
    bind_lead(case, 51, "lead")
    close(51, "requested")

    with case.registered():
        case.poll()
        case.poll()
    case.child.send_signal.assert_called_once_with(signal.SIGHUP)
    close(51, "accepted")

    del table[SERVER_OWNER], table[SERVER], table[TERMINAL_OWNER]
    table[TERMINAL] = Process(1, STAMP, "surviving terminal")
    close(51, "accepted")
    with transaction(directory, initialize=False, read_only=True) as db:
        assert db.execute("SELECT finish_receipt FROM attempt_exits").fetchall() == []

    del table[TERMINAL]
    table[SERVER] = Process(1, STAMP.replace(day=2), "unrelated reused pid")
    close(51, "exited")
    close(51, "exited")
    bind_lead(case, 60, "another-lead")
    refused = invoke_close(case, 60, case.receipt)
    assert refused.returncode == 1
    assert "only the dispatching lead" in refused.stderr
    case.child.send_signal.assert_called_once_with(signal.SIGHUP)
    with transaction(directory, initialize=False, read_only=True) as db:
        assert db.execute("SELECT finish_receipt, accepted FROM attempt_shutdowns").fetchall() == [
            (case.receipt, 1)
        ]
        assert db.execute("SELECT finish_receipt FROM attempt_exits").fetchall() == [
            (case.receipt,)
        ]
        assert db.execute(
            "SELECT attempt_id FROM attempt_finishes WHERE receipt=?", (neighbor_receipt,)
        ).fetchone() == (neighbor.attempt,)
    assert {pid: table[pid] for pid in witness} == witness


@pytest.mark.parametrize(
    ("caller", "kind", "reason"),
    [
        (1, "finish", "no fleet agent's session is calling"),
        (60, "finish", "only the dispatching lead"),
        (50, "dispatch", "unknown dispatch finish receipt"),
        (50, "attempt", "unknown dispatch finish receipt"),
    ],
)
def test_spore_close_refuses_before_recording_shutdown_or_exit(
    case: Case, caller: int, kind: str, reason: str
) -> None:
    bind_lead(case, 50, "lead")
    bind_lead(case, 60, "another-lead")
    receipts = {
        "finish": case.receipt,
        "dispatch": case.worker.receipt,
        "attempt": case.worker.attempt,
    }
    reply = invoke_close(case, caller, receipts[kind])
    assert reply.returncode == 1
    assert reason in reply.stderr
    with transaction(case.worker.directory, initialize=False, read_only=True) as db:
        assert (
            db.execute(
                "SELECT name FROM sqlite_schema WHERE name IN ('attempt_shutdowns', 'attempt_exits')"
            ).fetchall()
            == []
        )


def test_spore_close_rechecks_the_lead_after_waiting_for_the_writer(
    case: Case, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bind_lead(case, 50, "lead")
    case.worker.table[os.getpid()] = Process(50, STAMP, "fixture tool")
    monkeypatch.setenv("XDG_STATE_HOME", case.launch.env["XDG_STATE_HOME"])
    monkeypatch.setattr(_cmd_common, "processes", lambda: case.worker.table)

    @contextmanager
    def lose_binding(
        path: Path, *, initialize: bool, read_only: bool = False
    ) -> Iterator[sqlite3.Connection]:
        if not read_only:
            with transaction(path, initialize=False):
                with (
                    pytest.raises(sqlite3.OperationalError, match="database is locked"),
                    transaction(path, initialize=False, timeout=0),
                ):
                    pytest.fail("the writer is already held")
                with closing(sqlite3.connect(case.launch.db)) as db, db:
                    db.execute("UPDATE bindings SET state='ended' WHERE agent='lead'")
        with transaction(path, initialize=initialize, read_only=read_only) as db:
            yield db

    monkeypatch.setattr(attempt_shutdown, "transaction", lose_binding)
    assert cli.main(["spore", "close", case.receipt]) == 1
    assert "no fleet agent's session is calling" in capsys.readouterr().err
    with transaction(case.worker.directory, initialize=False, read_only=True) as db:
        assert attempt_shutdown.pending(db, SERVER_OWNER) == []


def test_idle_host_finds_its_close_and_keeps_exit_pending(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = case.worker.directory
    table = case.worker.table
    neighbor = {pid: Process(parent, STAMP, "fixture") for pid, parent in [(70, 1), (71, 70)]}
    table.update(neighbor)
    with case.registered() as ui, socket.socket(socket.AF_UNIX) as listener:
        now = 0.0

        def wait(
            child: object, *streams: socket.socket, timeout: float | None = None
        ) -> list[socket.socket]:
            nonlocal now
            if case.child.send_signal.called:
                assert timeout is None
                del table[SERVER]
                return []
            case.native.assert_not_called()
            assert timeout is not None and timeout > 0
            assert request_shutdown(directory, case.receipt) == "requested"
            assert request_shutdown(directory, case.receipt) == "requested"
            now += timeout
            return []

        def poll_child() -> int | None:
            if SERVER in table:
                return None
            case.child.returncode = 0
            return 0

        monkeypatch.setattr(host, "time", SimpleNamespace(monotonic=lambda: now))
        monkeypatch.setattr(host, "readable", wait)
        case.child.poll.side_effect = poll_child
        assert case.launch.serve(listener) == 0
        assert ui.recv(128) == b"drained\n"
    case.child.send_signal.assert_called_once_with(signal.SIGHUP)
    assert request_shutdown(directory, case.receipt) == "accepted"
    assert {pin.pid for pin in attempt_exit.verify_exit(directory, case.receipt).remaining} == {
        SERVER_OWNER,
        TERMINAL_OWNER,
        TERMINAL,
    }
    for pid in (SERVER_OWNER, TERMINAL_OWNER, TERMINAL):
        del table[pid]
    assert request_shutdown(directory, case.receipt) == "exited"
    assert {pid: table[pid] for pid in neighbor} == neighbor


@pytest.mark.parametrize("server_exits", [False, True])
def test_lost_accept_commit_retries_the_same_drain(case: Case, server_exits: bool) -> None:
    directory = case.worker.directory
    assert request_shutdown(directory, case.receipt) == "requested"
    with transaction(directory, initialize=False) as db:
        db.execute("""
            CREATE TABLE acceptance_fault (
                receipt TEXT REFERENCES attempt_finishes(receipt) DEFERRABLE INITIALLY DEFERRED
            ) STRICT
        """)
        db.execute("""
            CREATE TRIGGER lose_accept AFTER UPDATE ON attempt_shutdowns BEGIN
                INSERT INTO acceptance_fault VALUES ('fixture-invalid-reference');
            END
        """)
    with case.registered() as ui:
        case.poll()
        case.child.send_signal.assert_called_once_with(signal.SIGHUP)
        assert request_shutdown(directory, case.receipt) == "requested"
        with transaction(directory, initialize=False) as db:
            assert db.execute("SELECT COUNT(*) FROM acceptance_fault").fetchone() == (0,)
            db.execute("DROP TRIGGER lose_accept")
        if server_exits:
            case.child.returncode = 0
            del case.worker.table[SERVER]
            with socket.socket(socket.AF_UNIX) as listener:
                assert case.launch.serve(listener) == 0
                assert ui.recv(128) == b"drained\n"
        else:
            case.poll()
            case.poll()
    case.native.assert_called_once()
    case.child.send_signal.assert_called_once_with(signal.SIGHUP)
    assert request_shutdown(directory, case.receipt) == "accepted"


def test_shutdown_writer_contention_requires_a_new_native_observation(case: Case) -> None:
    directory = case.worker.directory
    assert request_shutdown(directory, case.receipt) == "requested"
    native = case.native.side_effect
    with case.registered(), closing(sqlite3.connect(directory / "dispatch.sqlite3")) as reader:

        def observe(*args: object, **kwargs: object) -> JSON:
            reply: JSON = native(*args, **kwargs)
            if case.native.call_count == 1:
                reader.execute("BEGIN")
                assert reader.execute("SELECT 1 FROM attempt_shutdowns").fetchone() == (1,)
            return reply

        case.native.side_effect = observe
        case.poll()
        reader.rollback()
        assert request_shutdown(directory, case.receipt) == "requested"
        sid = case.worker.sid
        case.worker.move_handle_to(str(uuid4()))
        case.poll()
        assert request_shutdown(directory, case.receipt) == "requested"
        case.child.send_signal.assert_not_called()
        case.worker.move_handle_to(sid)
        case.poll()
    assert request_shutdown(directory, case.receipt) == "accepted"
    case.child.send_signal.assert_called_once_with(signal.SIGHUP)


@pytest.mark.parametrize(
    "changed",
    [
        "terminal-exit",
        "different-pair",
        "start-changed",
        "parent-changed",
        "thread",
        "disconnected",
    ],
)
def test_uncertain_dispatch_pair_cannot_accept_close(case: Case, changed: str) -> None:
    directory = case.worker.directory
    assert request_shutdown(directory, case.receipt) == "requested"
    with case.registered() as ui:
        match changed:
            case "terminal-exit":
                del case.worker.table[TERMINAL]
            case "different-pair":
                case.worker.table[22] = Process(TERMINAL_OWNER, STAMP, "fixture")
                with transaction(directory, initialize=False) as db:
                    db.execute("UPDATE attempt_processes SET pid=22 WHERE pid=?", (TERMINAL,))
            case "start-changed":
                case.worker.table[TERMINAL] = Process(
                    TERMINAL_OWNER, STAMP.replace(second=1), "fixture"
                )
            case "parent-changed":
                case.worker.table[TERMINAL] = Process(1, STAMP, "fixture")
            case "thread":
                case.worker.move_handle_to(str(uuid4()))
            case "disconnected":
                ui.close()
            case _:
                pytest.fail(f"unknown test case {changed}")
        case.poll()
    assert request_shutdown(directory, case.receipt) == "requested"
    case.child.send_signal.assert_not_called()
    if changed == "terminal-exit":
        assert {p.pid for p in attempt_exit.verify_exit(directory, case.receipt).remaining} == {
            SERVER_OWNER,
            SERVER,
            TERMINAL_OWNER,
        }


def test_pinned_pair_closes_even_if_terminal_socket_dropped(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = case.worker.directory
    assert request_shutdown(directory, case.receipt) == "requested"
    with case.registered():
        case.transport.side_effect = pytest.fail
        monkeypatch.setattr(host, "socket_addresses", lambda *_, **__: set())
        case.poll()
    assert request_shutdown(directory, case.receipt) == "accepted"
    case.child.send_signal.assert_called_once_with(signal.SIGHUP)


def test_terminal_outside_saved_root_cannot_register(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = case.worker.table
    table[30] = Process(1, STAMP, "fixture")
    table[31] = Process(30, STAMP, "fixture")
    monkeypatch.setattr(host, "peer_pid", lambda _: 30)
    case.transport.side_effect = None
    case.transport.return_value = True
    ui, peer = socket.socketpair()
    with ui, peer, pytest.raises(ValueError, match="do not match both dispatch roots"):
        case.launch.register(peer, 31)
    monkeypatch.setattr(host, "peer_pid", lambda _: TERMINAL_OWNER)
    with case.registered():
        assert request_shutdown(case.worker.directory, case.receipt) == "requested"
        case.poll()
    case.child.send_signal.assert_called_once_with(signal.SIGHUP)


@pytest.mark.parametrize("problem", ["busy", "missing-root", "reused-root", "unsafe-store"])
def test_uncertain_dispatch_does_not_fall_back_to_valid_named_binding(
    case: Case, monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    directory = case.worker.directory
    with closing(sqlite3.connect(case.launch.db)) as db, db:
        db.execute(
            "INSERT INTO bindings(agent,harness,state,session_id,app_server_pid,app_server_socket,"
            "tmux_target) VALUES ('worker','codex','live',?,?,?,?)",
            (case.worker.sid, SERVER, str(case.launch.endpoint), "fixture"),
        )
    monkeypatch.setattr(host, "pane_root", lambda *_: 1)
    with closing(sqlite3.connect(directory / NAME)) as locker:
        if problem == "busy":
            locker.execute("BEGIN EXCLUSIVE")
        elif problem == "missing-root":
            with locker:
                locker.execute("DELETE FROM attempt_roots WHERE pid=?", (TERMINAL_OWNER,))
        elif problem == "reused-root":
            with locker:
                locker.execute(
                    "UPDATE attempt_roots SET started_at=started_at+1 WHERE pid=?",
                    (TERMINAL_OWNER,),
                )
        else:
            (directory / NAME).chmod(0o666)
        caller, peer = socket.socketpair()
        with caller, peer, pytest.raises((ValueError, sqlite3.OperationalError)):
            case.launch.register(peer, TERMINAL)
    assert case.launch.terminal is None
    if problem == "busy":
        with case.registered():
            assert case.launch.dispatched


def test_native_tool_cannot_close_a_dispatched_pair(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(host, "caller", lambda *_: pytest.fail("looked up a named caller"))
    with (
        case.registered(),
        socket.socket(socket.AF_UNIX) as conn,
        pytest.raises(ValueError, match="stored close or retirement request"),
    ):
        case.launch.request(conn, case.worker.sid)
    case.child.send_signal.assert_not_called()


def test_replaced_dispatch_store_cannot_authorize_close(case: Case) -> None:
    directory = case.worker.directory
    assert request_shutdown(directory, case.receipt) == "requested"
    with case.registered():
        replacement = directory / "replacement"
        shutil.copy2(directory / NAME, replacement)
        replacement.replace(directory / NAME)
        case.poll()
    case.child.send_signal.assert_not_called()
    assert request_shutdown(directory, case.receipt) == "requested"


@pytest.mark.parametrize(
    "changes_during", ["processes", "final-native", "receipt-reread", "deadline"]
)
def test_close_requires_fresh_observations_and_a_pending_request(
    case: Case, monkeypatch: pytest.MonkeyPatch, changes_during: str
) -> None:
    directory = case.worker.directory
    assert request_shutdown(directory, case.receipt) == "requested"
    with case.registered():
        if changes_during == "processes":

            def change_thread(*_: object, **__: object) -> dict[int, Process]:
                case.worker.move_handle_to(str(uuid4()))
                return dict(case.worker.table)

            monkeypatch.setattr(host, "processes", change_thread)
        else:
            native = case.native.side_effect
            now = 0.0

            def change_after_native(*args: object, **kwargs: object) -> JSON:
                nonlocal now
                observed: JSON = native(*args, **kwargs)
                if changes_during == "final-native":
                    del case.worker.table[TERMINAL]
                elif changes_during == "receipt-reread":
                    with transaction(directory, initialize=False) as db:
                        db.execute(
                            "UPDATE attempt_shutdowns SET accepted=1 WHERE finish_receipt=?",
                            (case.receipt,),
                        )
                else:
                    now = host.SHUTDOWN_BUDGET
                return observed

            monkeypatch.setattr(host, "time", SimpleNamespace(monotonic=lambda: now))
            case.native.side_effect = change_after_native
        case.poll()
    case.child.send_signal.assert_not_called()
    expected = "accepted" if changes_during == "receipt-reread" else "requested"
    assert request_shutdown(directory, case.receipt) == expected


def test_signal_error_leaves_close_pending_and_retryable(case: Case) -> None:
    directory = case.worker.directory
    assert request_shutdown(directory, case.receipt) == "requested"
    with case.registered():
        case.child.send_signal.side_effect = OSError("fixture signal failure")
        case.poll()
        assert request_shutdown(directory, case.receipt) == "requested"
        assert not case.launch.closing
        case.child.send_signal.side_effect = None
        case.poll()
    assert request_shutdown(directory, case.receipt) == "accepted"
    assert case.child.send_signal.call_count == 2


def test_child_reaped_by_send_signal_does_not_ack_or_close_terminal(case: Case) -> None:
    directory = case.worker.directory
    assert request_shutdown(directory, case.receipt) == "requested"
    with case.registered() as ui, socket.socket(socket.AF_UNIX) as listener:

        def reap(_sig: int) -> None:
            case.child.returncode = 0
            del case.worker.table[SERVER]

        case.child.send_signal.side_effect = reap
        assert case.launch.serve(listener) == 0
        assert ui.recv(128) == b""
    assert request_shutdown(directory, case.receipt) == "requested"
    assert {pin.pid for pin in attempt_exit.verify_exit(directory, case.receipt).remaining} == {
        SERVER_OWNER,
        TERMINAL_OWNER,
        TERMINAL,
    }


def test_disconnected_pair_is_cleared_even_without_a_receipt(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    with case.registered() as ui, socket.socket(socket.AF_UNIX) as listener:
        terminal = case.launch.terminal
        assert terminal is not None
        stream = terminal.stream

        def wait(
            child: object, *streams: socket.socket, timeout: float | None = None
        ) -> list[socket.socket]:
            if timeout is not None:
                assert streams == (listener, stream)
                ui.close()
                return [stream]
            assert streams == (listener,)
            case.child.returncode = 0
            return []

        monkeypatch.setattr(host, "readable", wait)
        assert case.launch.serve(listener) == 0
        assert terminal.stream.fileno() == -1
        assert case.launch.terminal is None
    case.native.assert_not_called()


@pytest.mark.parametrize(
    ("code", "budget", "error", "reason"),
    [
        ("import json; print(json.dumps({'body': 'x' * 40}))", 2.0, ValueError, "is too large"),
        ("import time; time.sleep(5)", 0.2, TimeoutError, "timed out"),
    ],
)
def test_native_report_refuses_oversize_or_timeout(
    monkeypatch: pytest.MonkeyPatch, code: str, budget: float, error: type[Exception], reason: str
) -> None:
    monkeypatch.setattr("slimemold.spores.dispatch_observation.REPORT_LIMIT", 32)
    deadline = time.monotonic() + budget
    with pytest.raises(error, match=reason):
        read_report((sys.executable, "-I", "-c", code), {}, lambda: host.time_left(deadline))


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


NO_RECORD = (
    "HooklineSinker has no record of the spore's session, "
    "and the spore's host cannot close without one"
)
PROBLEMS = (
    "HooklineSinker's session report has problems, "
    "and the spore's host cannot close until it is clean"
)
UNREADABLE = (
    "HooklineSinker's session report cannot be read, and the spore's host cannot close without it"
)

GAPS: dict[str, tuple[Callable[[JSON], str], str]] = {
    "expired": (lambda row: session_report(), NO_RECORD),
    "another-session": (
        lambda row: session_report({**row, "session": {"id": str(uuid4())}}),
        NO_RECORD,
    ),
    "stopped-row": (lambda row: session_report({**row, "running": False}), NO_RECORD),
    "problems": (lambda row: session_report(row, problems=({"message": "bad"},)), PROBLEMS),
    "not-json": (lambda row: "no report", UNREADABLE),
    "incomplete": (lambda row: json.dumps({"protocol": 1, "sessions": [row]}), UNREADABLE),
    "malformed-row": (lambda row: session_report({**row, "session": None}), UNREADABLE),
}


def requested_reply(
    case: Case, command: str, tools: Path | None
) -> tuple[list[str], dict[str, object]]:
    target = case.receipt if command == "close" else case.worker.attempt
    reply = invoke_spore(case, 50, command, target, tools=tools)
    assert reply.returncode == 0, reply.stderr
    body = json.loads(reply.stdout)
    assert body["state"] == "requested"
    lines = [line for line in reply.stderr.splitlines() if "HooklineSinker" in line]
    if command == "close":
        assert reply.stderr.splitlines() == lines
    return lines, body


@pytest.mark.parametrize("command", ["close", "retire"])
@pytest.mark.parametrize("gap", GAPS)
def test_requested_codex_close_says_why_the_host_cannot_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, gap: str
) -> None:
    case = codex_case(tmp_path, monkeypatch, finished=command == "close")
    bind_lead(case, 50, "lead")
    output, reason = GAPS[gap]
    lines, body = requested_reply(
        case, command, fake_hooklinesinker(tmp_path, output(case.worker.report))
    )
    assert lines == [f"slimemold spore {command}: {reason}"]
    assert set(body) == (
        {"receipt", "state"} if command == "close" else {"attempt", "receipt", "state", "queued"}
    )


@pytest.mark.parametrize("command", ["close", "retire"])
def test_requested_codex_close_with_a_record_says_nothing_about_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    case = codex_case(tmp_path, monkeypatch, finished=command == "close")
    bind_lead(case, 50, "lead")
    tools = fake_hooklinesinker(tmp_path, session_report(case.worker.report))
    assert requested_reply(case, command, tools)[0] == []


def test_missing_hooklinesinker_does_not_fail_a_close(case: Case) -> None:
    bind_lead(case, 50, "lead")
    assert requested_reply(case, "close", None)[0] == [f"slimemold spore close: {UNREADABLE}"]


def test_queued_close_says_nothing_about_an_expired_record(case: Case, tmp_path: Path) -> None:
    bind_lead(case, 50, "lead")
    assert invoke_close(case, 50, case.receipt).returncode == 0
    with case.registered():
        case.poll()
    reply = invoke_spore(
        case, 50, "close", case.receipt, tools=fake_hooklinesinker(tmp_path, session_report())
    )
    assert (json.loads(reply.stdout)["state"], reply.stderr) == ("accepted", "")


def failed_codex(case: Case, *, joined: bool, marked: bool = True) -> tuple[str, str]:
    w = case.worker
    bind_lead(case, 50, "lead")
    with transaction(w.directory, initialize=False) as db:
        if marked:
            failed_start.mark(db, w.attempt, "codex")
        db.execute(
            "UPDATE attempt_readiness SET answered=0,delivered=0,session=?,failure='startup timed out' WHERE attempt_id=?",
            (w.sid if joined else None, w.attempt),
        )
    return "retire", w.attempt


def test_failed_codex_legacy_launch_cannot_queue(unfinished: Case) -> None:
    retire = failed_codex(unfinished, joined=True, marked=False)
    assert (
        "did not record failed-start retirement support"
        in invoke_spore(unfinished, 50, *retire).stderr
    )


def test_failed_codex_refuses_unexpected_launch_assigned_session(unfinished: Case) -> None:
    case = unfinished
    w = case.worker
    retire = failed_codex(case, joined=False)
    with transaction(w.directory, initialize=False) as db:
        db.execute(
            "UPDATE attempt_start_identities SET session=? WHERE attempt_id=?", (w.sid, w.attempt)
        )
    assert "cannot assign an original thread" in invoke_spore(case, 50, *retire).stderr
    with transaction(w.directory, initialize=False, read_only=True) as db:
        assert not attempt_pulls.exists(db, failed_start.TABLE)


@pytest.mark.parametrize("joined", [False, True])
def test_failed_codex_verifies_only_complete_exit(unfinished: Case, *, joined: bool) -> None:
    case = unfinished
    w = case.worker
    retire = failed_codex(case, joined=joined)
    expected = (
        "did not pin the original Codex thread"
        if joined
        else "recorded startup processes still run"
    )
    assert expected in invoke_spore(case, 50, *retire).stderr
    with transaction(w.directory, initialize=False, read_only=True) as db:
        assert not attempt_pulls.exists(db, failed_start.TABLE)
    with case.registered():
        case.poll()
        case.child.send_signal.assert_not_called()
    for pid in (TERMINAL_OWNER, TERMINAL, SERVER_OWNER):
        del w.table[pid]
    assert expected in invoke_spore(case, 50, *retire).stderr
    del w.table[SERVER]
    assert "incomplete process snapshot" in invoke_spore(case, 50, *retire, partial=True).stderr
    receipt = retirement_reply(case, 50, "exited")
    assert retirement_reply(case, 50, "exited") == receipt
