import json
import sqlite3
import subprocess
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path

from slimemold.config.service_policy import StartDecision
from slimemold.fleet_cycle.cycle_force import Edges, Forcing
from slimemold.fleet_cycle.cycle_shutdown import Console
from slimemold.runtime.self_exit import Process
from slimemold.scheduler.clock_io import Services
from slimemold.sessions.terminal import Binding, Listed, Pane, Target

CLOCK = "slimemold-clock"
STARTED = "2027-01-15T07:00:00+00:00"
BEGAN = datetime(2027, 1, 15, 7, tzinfo=UTC)
A, B, C = "0a0a0a0a-aaaa", "0b0b0b0b-bbbb", "0c0c0c0c-cccc"
ID = "abcdef0123456789abcdef0123456789"
SOCKET = "/run/tmux/fleet"
HELD = "/work/widgets  fix-title  2 changed, 1 commits on no remote"
Reply = subprocess.CompletedProcess[str]


def answer(argv: list[str], payload: dict[str, object], code: int = 0) -> Reply:
    return subprocess.CompletedProcess(argv, code, json.dumps(payload), "")


class Wire:
    def __init__(self, *agents: str) -> None:
        self.calls: list[list[str]] = []
        self.envs: list[dict[str, str]] = []
        self.joined = {agent: agent for agent in agents}
        self.history: dict[str, list[dict[str, object]]] = {}
        self.rings: dict[str, dict[str, object]] = {}
        self.rejecting: set[str] = set()
        self.losing_ack: set[str] = set()
        self.garbling: set[str] = set()
        self.queueing: set[str] = set()
        self.seen: set[str] = set()
        self.forgotten: set[str] = set()
        self.retargeted: dict[str, dict[str, str]] = {}
        self.unchecked: str | None = None
        self.before: Callable[[list[str]], None] = lambda argv: None
        self.took: Callable[[float], None] = lambda seconds: None
        self.cost = 0.0
        self.granted: object = None
        self.agents: dict[str, dict[str, object] | None] = {}
        self.starting: dict[str, str] = {}
        self.becoming: dict[str, str] = {}
        self.launches: list[dict[str, str]] = []
        self.born: list[str] = []
        self.waited: list[bool] = []
        self.keys: set[str] = set()
        self.unlisted = False
        self.unreachable: set[str] = set()
        self.stray: dict[str, str] = {}

    def __call__(self, argv: list[str], *, env: dict[str, str], **kwargs: object) -> Reply:
        self.before(argv)
        self.granted = kwargs["timeout"]
        self.took(self.cost)
        self.calls.append(argv)
        self.envs.append(env)
        if argv[0] == "callboard":
            return self.callboard(argv)
        return self.bellhop(argv)

    def callboard(self, argv: list[str]) -> Reply:
        assert argv[1:3] == ["--as", CLOCK]
        command, rest = argv[3], argv[4:]
        if command == "who":
            people: list[dict[str, object]] = [{"handle": CLOCK, "kind": "human", "route": None}]
            people += [{"handle": h, "kind": "agent", "route": r} for h, r in self.joined.items()]
            return answer(argv, {"status": "ok", "you": CLOCK, "participants": people})
        if command == "admin" and rest[0] == "recovery-candidates":
            return answer(
                argv,
                {
                    "schema_version": 1,
                    "status": "ok",
                    "warnings": [],
                    "candidates": [],
                    "next_cursor": None,
                    "incomplete": False,
                    "skipped": [],
                },
            )
        if command == "history":
            agent = rest[0].removeprefix("@")
            if agent not in self.history:
                error = {"code": "conversation_not_found", "message": "no conversation"}
                return answer(argv, {"status": "error", "error": error}, 1)
            return answer(argv, {"status": "ok", "messages": self.history[agent]})
        assert command == "dm" and rest[2:] in (["--no-ping", "--json"], ["--json"])
        agent, body = rest[0], rest[1]
        messages = self.history.setdefault(agent, [])
        message: dict[str, object] = {
            "id": f"cb_{len(self.calls):012x}",
            "sender": CLOCK,
            "body": body,
            "receipts": [
                {"recipient": agent, "ping": "none", "ping_state": None}
                if "--no-ping" in rest
                else {"recipient": agent, "ping": "idle", "ping_state": "sent"}
            ],
        }
        messages.append(message)
        if agent in self.garbling:
            self.garbling.discard(agent)
            return subprocess.CompletedProcess(argv, 0, '{"status": "ok", "mess', "")
        if agent in self.losing_ack:
            self.losing_ack.discard(agent)
            raise subprocess.TimeoutExpired(argv, 12)
        return answer(argv, {"status": "ok", "message": message})

    def running(self, agent: str, session: str, cause: str = "launch") -> None:
        self.agents[agent] = {"state": "live", "session_id": session, "cause": cause}

    def stopped(self, agent: str, session: str = "gone") -> None:
        self.agents[agent] = {
            "state": "failed",
            "session_id": session,
            "cause": "launch",
            "detail": "process exited",
        }

    def bound(self, agent: str, state: str, detail: str) -> None:
        self.agents[agent] = {
            "state": state,
            "session_id": None,
            "cause": "launch",
            "detail": detail,
        }

    def settle(self) -> None:
        for agent, binding in self.agents.items():
            if binding and binding["state"] == "starting" and agent in self.becoming:
                outcome = self.becoming.pop(agent)
                if outcome == "live":
                    again = f"-{self.born.count(agent) + 1}" if agent in self.born else ""
                    self.born.append(agent)
                    self.running(agent, f"new-{agent}{again}", str(binding["cause"]))
                else:
                    self.bound(agent, "failed", f"start failed: {outcome}")

    def inventory(self, argv: list[str]) -> Reply:
        if self.unlisted:
            raise subprocess.TimeoutExpired(argv, 12)
        if argv[1] == "agents":
            rows: list[dict[str, object]] = [
                {"agent": agent, "harness": "claude", "configured": True, "binding": binding}
                for agent, binding in self.agents.items()
            ]
            return answer(argv, {"status": "ok", "agents": rows})
        live = [
            {
                "session_id": binding["session_id"],
                "agent": agent,
                "reachable": agent not in self.unreachable,
            }
            for agent, binding in self.agents.items()
            if binding and binding["state"] == "live"
        ]
        stray = [{"session_id": sid, "agent": agent} for agent, sid in self.stray.items()]
        return answer(argv, {"status": "ok", "sessions": [*live, *stray]})

    def launch(self, argv: list[str]) -> Reply:
        agent, rest = argv[2], argv[3:]
        assert rest[0::2][:4] == ["--cause", "--from", "--key", "--prompt"]
        assert rest[3] == CLOCK and rest[8:] in (["--no-wait", "--json"], ["--json"])
        asked = {"agent": agent, "cause": rest[1], "key": rest[5], "prompt": rest[7]}
        self.waited.append("--no-wait" not in rest)
        self.launches.append(asked)
        if asked["key"] in self.keys:
            return answer(argv, {"status": "ok", "message": {"key": asked["key"]}})
        self.keys.add(asked["key"])
        outcome = self.starting.pop(agent, "live")
        if outcome == "refused":
            detail = "start failed: tmux new-session failed: no space"
            self.bound(agent, "failed", detail)
            error = {"code": "launch_failed", "message": f"cannot launch '{agent}': {detail}"}
            return answer(argv, {"status": "error", "error": error}, 1)
        self.bound(agent, "starting", "waiting for the harness")
        self.agents[agent] = {**(self.agents[agent] or {}), "cause": asked["cause"]}
        if outcome == "stalls":
            assert isinstance(self.granted, float | int)
            self.took(self.granted)
            raise subprocess.TimeoutExpired(argv, self.granted)
        if outcome == "reply lost":
            self.becoming[agent] = "live"
            raise subprocess.TimeoutExpired(argv, 105)
        if outcome == "reply broken":
            self.becoming[agent] = "live"
            return subprocess.CompletedProcess(argv, 0, "", "")
        if outcome != "stuck":
            self.becoming[agent] = outcome
        return answer(argv, {"status": "ok", "message": {"key": asked["key"]}})

    def bellhop(self, argv: list[str]) -> Reply:
        if argv[1] in ("agents", "sessions"):
            return self.inventory(argv)
        if argv[1] == "launch":
            return self.launch(argv)
        if argv[1] == "status":
            wanted = argv[2:-1]
            assert wanted and argv[-1] == "--json"
            if self.unlisted:
                raise subprocess.TimeoutExpired(argv, 12)
            found = [
                {
                    **ring,
                    "state": "confirmed" if self.shown(ring) else ring["state"],
                    "target": self.retargeted.get(str(ring["id"]), ring["target"]),
                }
                for ring in self.rings.values()
                if ring["id"] in wanted and ring["id"] not in self.forgotten
            ]
            known = {ring["id"] for ring in found}
            warnings = [f"unknown message id {ring}" for ring in wanted if ring not in known]
            if self.unchecked:
                warnings.append(f"cannot recheck transcripts: {self.unchecked}")
            return answer(argv, {"status": "ok", "warnings": warnings, "messages": found})
        assert argv[:2] == ["bellhop", "send"] and argv[4] == "--key"
        assert argv[6:] == ["--urgency", "now", "--from", CLOCK, "--json"]
        session, key = argv[2], argv[5]
        if key not in self.rings:
            state = "failed" if session in self.rejecting else "sent"
            state = "pending" if session in self.queueing else state
            self.rejecting.discard(session)
            self.queueing.discard(session)
            target = {"kind": "session", "session_id": session}
            ring = f"bh_{len(self.rings):012x}"
            self.rings[key] = {"id": ring, "state": state, "key": key, "target": target}
        stored = self.rings[key]
        if stored["state"] == "failed":
            error = {"code": "push_rejected", "message": "the session rejected the push"}
            return answer(argv, {"status": "error", "error": error, "message": stored}, 1)
        return answer(argv, {"status": "ok", "message": stored})

    def shown(self, ring: dict[str, object]) -> bool:
        target = ring["target"]
        assert isinstance(target, dict)
        return ring["state"] == "sent" and target["session_id"] in self.seen

    def sent(self) -> list[tuple[str, ...]]:
        return [
            (call[0], call[3], call[4]) if call[0] == "callboard" else (call[0], call[2], call[5])
            for call in self.calls
            if call[3] == "dm" or call[:2] == ["bellhop", "send"]
        ]

    def launched(self) -> list[str]:
        return [asked["agent"] for asked in self.launches]


class Fleet:
    def __init__(self, directory: Path, *agents: str, wait: float = 60) -> None:
        self.directory = directory
        self.wire = Wire(*agents)
        self.bindings: dict[str, Binding] = {}
        self.table: dict[int, Process] = {1: Process(0, BEGAN, "init")}
        self.at = 1000.0
        self.said: list[str] = []
        self.leaving: dict[float, int] = {}
        self.table_fails = 0
        self.failure: Exception = OSError("ps did not answer")
        self.console = Console(
            self.said.append, lambda: self.at, lambda: self.at - 1000, self.sleep, wait
        )
        self.recipients = frozenset(agents)
        self.wire.took = self.passed
        self.panes: dict[str, tuple[Pane, ...]] = {}
        self.listings: list[str] = []
        self.tmux_problem: str | None = None
        self.closed: list[tuple[str, str]] = []
        self.tmux_refuses: str | None = None
        self.tmux_silent: str | None = None
        self.fading: list[tuple[float, int]] = []
        self.lingering: dict[int, float] = {}
        self.surviving: set[int] = set()
        self.blind = False
        self.pause = StartDecision("paused", "held by the administrator")
        self.unsaved: tuple[list[str], list[str]] = ([HELD], [])
        self.own = 9999
        self.noted: list[Mapping[str, object]] = []
        self.history_fails: Exception | None = None
        self.table[self.own] = Process(1, BEGAN, "python")

    def passed(self, seconds: float) -> None:
        self.at += seconds

    def bind(
        self,
        agent: str,
        session: str,
        pid: int | None,
        harness: str = "claude",
        pane: str | None = None,
    ) -> None:
        root = pid + 1000 if pane is not None and pid is not None else 1
        target = Target(SOCKET, agent, pane) if pane is not None else None
        self.bindings[agent] = Binding(harness, session, target, pid, STARTED if pid else None)
        if pane is not None and pid is not None:
            self.table[root] = Process(1, BEGAN, "zsh")
            self.panes[pane] = (Pane(root, "$1", agent),)
        if pid:
            self.table[pid] = Process(root, BEGAN, harness)

    def list_panes(self, socket: str) -> tuple[Listed, str | None]:
        self.listings.append(socket)
        if self.tmux_problem is not None:
            return None, self.tmux_problem
        return (dict(self.panes) if socket == SOCKET else {}), None

    def inside(self, root: int) -> list[int]:
        found = [root]
        for pid in found:
            found.extend(p for p, process in self.table.items() if process.parent == pid)
        return found

    def close(self, socket: str, pane: str, root: int) -> tuple[bool | None, str]:
        self.closed.append((socket, pane))
        if self.tmux_refuses is not None:
            return None, self.tmux_refuses
        listed = self.panes.get(pane, ()) if socket == SOCKET else ()
        if not listed or listed[0].root != root:
            return False, ""
        del self.panes[pane]
        for pid in self.inside(root):
            if pid in self.lingering:
                self.fading.append((self.at + self.lingering[pid], pid))
            elif pid not in self.surviving:
                del self.table[pid]
        return (True, "") if self.tmux_silent is None else (None, self.tmux_silent)

    def processes(self) -> dict[int, Process]:
        if self.blind:
            raise sqlite3.OperationalError("database is locked")
        return dict(self.table)

    def note(self, event: Mapping[str, object]) -> None:
        if self.history_fails is not None:
            raise self.history_fails
        self.noted.append(event)

    def edges(self) -> Edges:
        return Edges(
            look=self.look,
            processes=self.processes,
            panes=self.list_panes,
            close=self.close,
            pause=lambda: self.pause,
            unsaved=lambda: self.unsaved,
            note=self.note,
            own=self.own,
        )

    def forcing(self, *, unseen: bool = False, edges: Edges | None = None) -> Forcing:
        return Forcing(edges or self.edges(), self.directory, self.console, unseen)

    def sleep(self, seconds: float) -> None:
        self.at += seconds
        self.wire.settle()
        for when, pid in [*self.leaving.items(), *self.fading]:
            if self.at >= when:
                self.table.pop(pid, None)

    def look(self) -> tuple[dict[str, Binding], dict[int, Process]]:
        if self.table_fails and self.at > 1000:
            self.table_fails -= 1
            raise self.failure
        return dict(self.bindings), dict(self.table)

    def services(self) -> Services:
        return Services({}, self.recipients)
