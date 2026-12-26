import json
import shutil
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from slimemold.fleet_cycle import cycle_start
from slimemold.fleet_cycle.cycle_record import NAME, Asked, Cycle, save
from slimemold.fleet_cycle.cycle_shutdown import Console
from slimemold.runtime.events import Sink
from slimemold.runtime.self_exit import Process
from slimemold.scheduler.clock_io import JSON, NoConversation, ServiceError, Services
from slimemold.scheduler.journal import DAY, HARNESS, Journal
from slimemold.scheduler.schedule import Cron, Job, Slot, parse_schedule
from slimemold.scheduler.tick import Dispatch, TickClock, Wait, tick
from slimemold.sessions import attach_start
from slimemold.sessions.terminal import Verified

HARNESSES = ("claude", "codex", "pi")
DIRECTIONS = [(old, new) for old in HARNESSES for new in HARNESSES if old != new]
OLD = "old-session"
BOOT = datetime(2027, 1, 15, 7, tzinfo=UTC)
BINDINGS = """CREATE TABLE bindings (agent PRIMARY KEY, harness, state, session_id, pid,
process_started_at, app_server_socket, app_server_pid, tmux_target, cause, detail)"""
BIND = """INSERT OR REPLACE INTO bindings VALUES ('test', :harness, :state, :session_id, :pid,
:process_started_at, NULL, :app_server_pid, :tmux_target, :cause, :detail)"""
UNBOUND = dict.fromkeys(
    ("session_id", "pid", "process_started_at", "app_server_pid", "tmux_target", "detail")
)
PANE_CLOSED = "start failed: the agent's tmux pane closed before it was ready"


class Killed(BaseException):
    pass


class Machine:
    def __init__(self, home: Path, before: str, configured: str) -> None:
        self.configured = configured
        self.table = {1: Process(0, BOOT, "launchd")}
        self.panes: dict[str, int] = {}
        self.pids = 100
        self.store = home / "bellhop/bellhop.sqlite"
        self.store.parent.mkdir()
        with closing(sqlite3.connect(self.store)) as conn, conn:
            conn.execute("CREATE TABLE meta (key, value)")
            conn.execute("INSERT INTO meta VALUES ('schema_version', '3')")
            conn.execute(BINDINGS)
        self.messages: list[JSON] = []
        self.rings: list[str] = []
        self.launches: list[str] = []
        self.outcomes: list[str] = []
        self.lost_message = False
        self.open(before, OLD, "manual")

    def bind(self, **values: object) -> None:
        with closing(sqlite3.connect(self.store)) as conn, conn:
            conn.execute(BIND, UNBOUND | values)

    @property
    def binding(self) -> JSON:
        with closing(sqlite3.connect(self.store)) as conn:
            conn.row_factory = sqlite3.Row
            return dict(conn.execute("SELECT * FROM bindings").fetchone())

    def spawn(self, parent: int, executable: str) -> int:
        self.pids += 1
        pid = self.pids
        self.table[pid] = Process(parent, BOOT + timedelta(seconds=pid), executable)
        return pid

    def open(self, harness: str, sid: str, cause: str) -> None:
        assert len(self.table) == 1, "two sessions of one agent"
        pane = f"%{len(self.launches) + 1}"
        root = self.spawn(1, "zsh")
        self.panes[pane] = root
        main = self.spawn(root, harness)
        codex = harness == "codex"
        if codex:
            self.spawn(root, harness)
        self.bind(
            harness=harness,
            state="live",
            session_id=sid,
            pid=None if codex else main,
            app_server_pid=main if codex else None,
            process_started_at=self.table[main].start.isoformat(),
            tmux_target=f"-S /test/tmux test:{pane}",
            cause=cause,
        )

    def exit(self) -> None:
        codex = self.binding["harness"] == "codex"
        detail = "app server exited" if codex else "process exited"
        self.bind(**self.binding | {"state": "failed", "detail": detail})
        self.table = {1: self.table[1]}
        self.panes.clear()

    def request(self, args: Sequence[str], env: Mapping[str, str], timeout: float) -> JSON:
        return {"callboard": self.callboard, "bellhop": self.bellhop}[args[0]](list(args[1:]))

    def callboard(self, args: list[str]) -> JSON:
        if args[0] == "who":
            return {"you": "clock", "participants": [{"handle": "test", "route": "test"}]}
        if args[0] == "history":
            if not self.messages:
                raise NoConversation("no conversation")
            return {"messages": self.messages}
        assert args[0] == "dm"
        message = {"id": f"cb_{len(self.messages):012x}", "sender": "clock", "body": args[2]}
        self.messages.append(message)
        if self.lost_message:
            self.lost_message = False
            raise ServiceError("callboard dm timed out; outcome unknown")
        return {"message": message}

    def bellhop(self, args: list[str]) -> JSON:
        bound = self.binding
        if args[0] == "agents":
            shown = {k: bound[k] for k in ("state", "session_id", "cause", "detail")}
            row = {"agent": "test", "configured": True, "harness": self.configured}
            return {"agents": [row | {"binding": shown}]}
        if args[0] == "sessions":
            row = {"agent": "test", "harness": bound["harness"], "reachable": True}
            live = bound["state"] == "live"
            return {"sessions": [row | {"session_id": bound["session_id"]}] if live else []}
        if args[0] == "send":
            assert bound["state"] == "live" and args[1] == bound["session_id"]
            self.rings.append(args[1])
            return {"message": {"state": "sent"}}
        assert args[0] == "launch"
        return self.launch(args[args.index("--cause") + 1])

    def launch(self, cause: str) -> JSON:
        outcome = self.outcomes.pop(0) if self.outcomes else "ready"
        if outcome == "killed":
            raise Killed
        self.launches.append(cause)
        if outcome == "pane closed":
            assert len(self.table) == 1, "two sessions of one agent"
            self.bind(harness=self.configured, state="failed", cause=cause, detail=PANE_CLOSED)
            raise ServiceError(PANE_CLOSED)
        self.open(self.configured, f"new-session-{len(self.launches)}", cause)
        return {}


class Case:
    def __init__(self, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.home, self.monkeypatch = home, monkeypatch
        self.at = datetime.now().replace(hour=10, minute=30, second=0, microsecond=0).timestamp()
        self.elapsed = 0.0
        self.schedule = home / "schedule.jsonl"
        self.journal = Journal(home / "state")
        self.services = Services({"HOME": str(home), "XDG_STATE_HOME": str(home)})
        self.events: list[JSON] = []
        self.sleeping: Callable[[], None] = lambda: None
        self.jobs("restart")

    def jobs(self, *actions: str) -> None:
        crons = {"restart": "30 10 * * *", "launch": "*/30 * * * *"}
        rows = [json.dumps({"agent": "test", "action": a, "cron": crons[a]}) for a in actions]
        self.schedule.write_text("\n".join(rows))

    def running(self, before: str, configured: str) -> Machine:
        machine = Machine(self.home, before, configured)
        patch = self.monkeypatch.setattr
        patch("slimemold.scheduler.clock_io.request", machine.request)
        patch("slimemold.adapters.codex.codex_exit.processes", lambda: machine.table)
        patch("slimemold.adapters.codex.codex_exit.pid_gone", lambda pid: pid not in machine.table)
        patch("slimemold.adapters.codex.codex_exit.inventory", lambda socket, env: machine.panes)
        patch(
            "slimemold.adapters.codex.codex_exit.pane_root",
            lambda target, env: machine.panes.get(target.rpartition(":")[2]),
        )
        return machine

    def sleep(self, seconds: float) -> None:
        self.elapsed += seconds
        self.sleeping()

    def tick(self, minute: int = 0) -> JSON:
        begun = self.elapsed
        written: list[JSON] = []
        tick(
            self.schedule,
            Dispatch(self.journal, self.services, Wait(lambda: self.elapsed, self.sleep)),
            TickClock(lambda: self.at + minute * 60 + self.elapsed - begun),
            apply=True,
            sink=Sink(lambda line: written.append(json.loads(line)), lambda *_: None),
        )
        self.events += written
        slots = [event for event in written if event["event"] == "slot"]
        return slots[-1] if slots else {}

    @property
    def slot(self) -> Slot:
        return Slot(Job("test", "restart", Cron.parse("30 10 * * *")), int(self.at // 60))


@pytest.fixture
def case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Case:
    return Case(tmp_path, monkeypatch)


def replaced(machine: Machine) -> bool:
    bound = machine.binding
    return (bound["state"], bound["harness"]) == ("live", machine.configured)


@pytest.mark.parametrize(("before", "configured"), DIRECTIONS)
def test_a_restart_starts_the_new_harness_once_the_old_session_has_exited(
    case: Case, before: str, configured: str
) -> None:
    machine = case.running(before, configured)
    case.sleeping = machine.exit
    done = case.tick()
    assert (done["status"], done["session_id"]) == ("fired", "new-session-1")
    assert machine.rings == [OLD] and len(machine.launches) == 1
    assert replaced(machine) and case.journal.pending(case.slot) is None


@pytest.mark.parametrize(("before", "configured"), DIRECTIONS)
def test_a_restart_of_a_session_that_is_already_gone_starts_the_new_harness(
    case: Case, before: str, configured: str
) -> None:
    machine = case.running(before, configured)
    machine.exit()
    assert case.tick()["status"] == "fired"
    assert machine.messages == [] and len(machine.launches) == 1 and replaced(machine)


def killed_while_waiting(case: Case, machine: Machine) -> None:
    def killed() -> None:
        raise Killed

    case.sleeping = killed
    with pytest.raises(Killed):
        case.tick()
    machine.exit()


def killed_at_the_launch(case: Case, machine: Machine) -> None:
    machine.outcomes = ["killed"]
    case.sleeping = machine.exit
    with pytest.raises(Killed):
        case.tick()


def notice_reply_lost(case: Case, machine: Machine) -> None:
    machine.lost_message = True
    assert case.tick()["status"] == "error"
    machine.exit()


@pytest.mark.parametrize(("before", "configured"), DIRECTIONS)
@pytest.mark.parametrize(
    ("interrupted", "minute"),
    [
        (notice_reply_lost, 1),
        (killed_while_waiting, 1),
        (killed_while_waiting, 20),
        (killed_at_the_launch, 1),
        (killed_at_the_launch, 20),
    ],
)
def test_a_restart_interrupted_after_its_notice_is_finished_by_a_later_tick(
    case: Case,
    before: str,
    configured: str,
    interrupted: Callable[[Case, Machine], None],
    minute: int,
) -> None:
    machine = case.running(before, configured)
    interrupted(case, machine)
    case.sleeping = lambda: None
    assert machine.launches == []
    assert case.tick(minute)["status"] == "fired"
    assert len(machine.messages) == 1 and len(machine.launches) == 1 and replaced(machine)


@pytest.mark.parametrize("configured", ["claude", "pi"])
def test_a_codex_process_that_outlives_its_session_holds_the_start_of_another_harness(
    case: Case, configured: str
) -> None:
    machine = case.running("codex", configured)
    table, panes = dict(machine.table), dict(machine.panes)
    killed_while_waiting(case, machine)
    case.sleeping = lambda: None
    machine.table, machine.panes = table, panes
    assert case.tick(1)["status"] == "deferred"
    assert machine.launches == []
    machine.table = {1: table[1]}
    machine.panes = {}
    assert case.tick(2)["status"] == "fired" and replaced(machine)


@pytest.mark.parametrize(("before", "configured"), DIRECTIONS)
def test_a_keepalive_starts_the_new_harness_after_every_start_of_the_restart_failed(
    case: Case, before: str, configured: str
) -> None:
    case.jobs("restart", "launch")
    machine = case.running(before, configured)
    case.sleeping = machine.exit
    machine.outcomes = ["pane closed"] * 3
    case.tick()
    case.tick(20)
    assert case.tick(60)["status"] == "error"
    assert len(machine.launches) == 3
    done = case.tick(61)
    assert (done["status"], done["action"]) == ("fired", "launch"), done
    assert replaced(machine)


@pytest.mark.parametrize(("before", "configured"), DIRECTIONS)
def test_a_restart_counts_a_replacement_that_something_else_started(
    case: Case, before: str, configured: str
) -> None:
    machine = case.running(before, configured)
    killed_while_waiting(case, machine)
    case.sleeping = lambda: None
    machine.launch("launch")
    done = case.tick(10)
    assert (done["status"], done.get("session_id")) == ("fired", "new-session-1"), done
    assert len(machine.launches) == 1 and case.journal.pending(case.slot) is None


@pytest.mark.parametrize(("before", "configured"), DIRECTIONS)
def test_a_pending_restart_from_a_build_that_noted_no_harness_is_finished(
    case: Case, before: str, configured: str
) -> None:
    machine = case.running(before, configured)
    killed_while_waiting(case, machine)
    shutil.rmtree(case.journal.root / HARNESS)
    case.sleeping = lambda: None
    assert case.tick(10)["status"] == "fired"
    assert len(machine.launches) == 1 and replaced(machine)


@pytest.mark.parametrize(("before", "generation"), [("claude", set()), ("codex", {"generation"})])
def test_a_pending_restart_keeps_the_fields_an_earlier_build_reads(
    case: Case, before: str, generation: set[str]
) -> None:
    killed_while_waiting(case, case.running(before, "pi"))
    fields = {"action", "old", "sending", "message", "attempt", "notice_attempt"}
    written = json.loads(case.journal.file("pending", case.slot).read_text())
    assert set(written) == fields | generation


@pytest.mark.parametrize(
    "note",
    [
        '{"session_id": "another-session", "harness": "claude"}',
        '{"session_id": "old-session", "harness": "codex"}',
        '{"session_id": "old-session"}',
        '["claude"]',
        "{",
    ],
)
def test_a_note_that_does_not_clear_the_old_session_leaves_the_agent_waiting(
    case: Case, note: str
) -> None:
    machine = case.running("claude", "codex")
    killed_while_waiting(case, machine)
    case.journal.file(HARNESS, case.slot).write_text(note)
    case.sleeping = lambda: None
    machine.launch("launch")
    waiting = case.tick(10)
    assert (waiting["status"], waiting["reason"]) == (
        "deferred",
        "cannot establish previous Codex launch generation",
    )


def test_the_note_goes_with_its_restart(case: Case) -> None:
    machine = case.running("claude", "codex")
    note = case.journal.file(HARNESS, case.slot)
    killed_while_waiting(case, machine)
    assert json.loads(note.read_text()) == {"session_id": OLD, "harness": "claude"}
    case.sleeping = lambda: None
    case.tick(1)
    assert not note.exists()


def test_the_note_of_a_restart_that_was_never_finished_is_pruned(case: Case) -> None:
    killed_while_waiting(case, case.running("claude", "codex"))
    note = case.journal.file(HARNESS, case.slot)
    assert note.exists()
    assert case.journal.prune(note.stat().st_mtime + DAY + 1) == []
    assert not note.exists()


@pytest.mark.parametrize(("before", "configured"), DIRECTIONS)
def test_cycle_start_starts_the_new_harness(case: Case, before: str, configured: str) -> None:
    machine = case.running(before, configured)
    machine.exit()
    asked = Asked("test", OLD, before, 10, BOOT.isoformat(), "rung", "cb_00000000000a", 0, 950)
    save(case.home / NAME, Cycle("a" * 32, int(case.at), (asked,)))
    console = Console(lambda _: None, lambda: case.at, lambda: case.elapsed, case.sleep, 30)
    status, _ = cycle_start.start(case.services, case.home, console, "5" * 32)
    assert status == 0 and replaced(machine)


def attached(case: Case) -> None:
    edges = attach_start.Edges(
        lambda _: None, lambda _: None, lambda: case.at + 7200, lambda: case.elapsed, case.sleep
    )
    jobs, _ = parse_schedule(case.schedule.read_text())
    records = attach_start.Records(case.services, jobs, case.journal)
    found = Verified(("$1", "%9"), None)
    attach_start.start("test", records, lambda _: found, edges, run_id="6" * 32)


@pytest.mark.parametrize(("before", "configured"), DIRECTIONS)
@pytest.mark.parametrize("restart", ["none", "interrupted", "start failed"])
def test_attach_starts_the_new_harness(
    case: Case, before: str, configured: str, restart: str
) -> None:
    machine = case.running(before, configured)
    if restart == "none":
        machine.exit()
    elif restart == "interrupted":
        killed_while_waiting(case, machine)
    else:
        machine.outcomes = ["pane closed"]
        case.sleeping = machine.exit
        assert case.tick()["status"] == "error"
    case.sleeping = lambda: None
    attached(case)
    assert replaced(machine)
