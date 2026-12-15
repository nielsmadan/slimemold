import json
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from slimemold.clock_io import Services
from slimemold.cycle_shutdown import Console
from slimemold.self_exit import Process
from slimemold.terminal import Binding

CLOCK = "slimemold-clock"
STARTED = "2027-01-15T07:00:00+00:00"
BEGAN = datetime(2027, 1, 15, 7, tzinfo=UTC)
A, B, C = "0a0a0a0a-aaaa", "0b0b0b0b-bbbb", "0c0c0c0c-cccc"
ID = "abcdef0123456789abcdef0123456789"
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
        self.before: Callable[[list[str]], None] = lambda argv: None

    def __call__(self, argv: list[str], *, env: dict[str, str], **kwargs: object) -> Reply:
        self.before(argv)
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
        if command == "history":
            agent = rest[0].removeprefix("@")
            if agent not in self.history:
                error = {"code": "conversation_not_found", "message": "no conversation"}
                return answer(argv, {"status": "error", "error": error}, 1)
            return answer(argv, {"status": "ok", "messages": self.history[agent]})
        assert command == "dm" and rest[2:] == ["--no-ping", "--json"]
        agent, body = rest[0], rest[1]
        messages = self.history.setdefault(agent, [])
        message: dict[str, object] = {
            "id": f"cb_{len(self.calls):012x}",
            "sender": CLOCK,
            "body": body,
        }
        messages.append(message)
        if agent in self.garbling:
            self.garbling.discard(agent)
            return subprocess.CompletedProcess(argv, 0, '{"status": "ok", "mess', "")
        if agent in self.losing_ack:
            self.losing_ack.discard(agent)
            raise subprocess.TimeoutExpired(argv, 12)
        return answer(argv, {"status": "ok", "message": message})

    def bellhop(self, argv: list[str]) -> Reply:
        assert argv[:2] == ["bellhop", "send"] and argv[4] == "--key"
        assert argv[6:] == ["--from", CLOCK, "--json"]
        session, key = argv[2], argv[5]
        if key not in self.rings:
            state = "failed" if session in self.rejecting else "sent"
            state = "pending" if session in self.queueing else state
            self.rejecting.discard(session)
            self.queueing.discard(session)
            target = {"kind": "session", "session_id": session}
            self.rings[key] = {"state": state, "key": key, "target": target}
        stored = self.rings[key]
        if stored["state"] == "failed":
            error = {"code": "push_rejected", "message": "the session rejected the push"}
            return answer(argv, {"status": "error", "error": error, "message": stored}, 1)
        return answer(argv, {"status": "ok", "message": stored})

    def sent(self) -> list[tuple[str, ...]]:
        return [
            (call[0], call[3], call[4]) if call[0] == "callboard" else (call[0], call[2], call[5])
            for call in self.calls
            if call[3] == "dm" or call[0] == "bellhop"
        ]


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
        self.console = Console(self.said.append, lambda: self.at, lambda: self.at, self.sleep, wait)
        self.recipients = frozenset(agents)

    def bind(self, agent: str, session: str, pid: int | None, harness: str = "claude") -> None:
        self.bindings[agent] = Binding(harness, session, None, pid, STARTED if pid else None)
        if pid:
            self.table[pid] = Process(1, BEGAN, harness)

    def sleep(self, seconds: float) -> None:
        self.at += seconds
        for when, pid in self.leaving.items():
            if self.at >= when:
                self.table.pop(pid, None)

    def look(self) -> tuple[dict[str, Binding], dict[int, Process]]:
        if self.table_fails and self.at > 1000:
            self.table_fails -= 1
            raise OSError("ps did not answer")
        return dict(self.bindings), dict(self.table)

    def services(self) -> Services:
        return Services({}, self.recipients)
