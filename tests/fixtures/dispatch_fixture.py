import os
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from slimemold.runtime import launch_records
from slimemold.runtime.launch_records import Kind
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process
from slimemold.scheduler.clock_io import JSON
from slimemold.spores import attempt_exit, attempt_finish, attempt_members, attempt_readiness
from slimemold.spores.attempt_finish import Completion, Dropped, FinishReport, finish_attempt
from slimemold.spores.attempt_members import StartedMember, pin_launch
from slimemold.spores.attempt_readiness import Readiness, answer_startup, check_readiness
from slimemold.spores.attempt_shutdown import ShutdownState, close_spore
from slimemold.spores.dispatch import Request, begin_attempt, record_request

STAMP = datetime(2026, 1, 1, tzinfo=UTC)


class Worker:
    def __init__(  # noqa: PLR0913
        self,
        directory: Path,
        harness: str,
        patch: pytest.MonkeyPatch,
        *,
        task: str = "work",
        first_process: tuple[int, datetime] = (10, STAMP),
        existing: tuple[str, str] | None = None,
    ) -> None:
        self.directory = directory
        if existing is None:
            self.receipt = record_request(
                directory, Request("project", task, "lead", "profile", "Fixture")
            )
            self.attempt = begin_attempt(directory, self.receipt).id
        else:
            self.receipt, self.attempt = existing
        self.deadline = int(time.time()) + 60
        self.harness = harness
        self.sid = str(UUID(self.attempt)) if harness != "codex" else str(uuid4())
        first_pid, stamp = first_process
        self.native = first_pid if harness == "pi" else first_pid + 1
        self.table = {
            1: Process(0, STAMP, "/init"),
            os.getpid(): Process(self.native, stamp, "tool"),
        }
        patch.setattr(attempt_members, "processes", lambda: self.table)
        patch.setattr(attempt_readiness, "processes", lambda **_: self.table)
        members = {}
        token = self.attempt[:8] if harness == "codex" else uuid4().hex
        launch = launch_records.Launch("worker", token, directory / "launches")
        for kind, pid in (
            [(Kind(harness), first_pid)]
            if harness != "codex"
            else [(Kind.CODEX_SERVER, first_pid), (Kind.CODEX_TERMINAL, first_pid + 10)]
        ):
            self.table[pid] = Process(1, stamp, "fixture")
            owner = Generation(pid, int(stamp.timestamp()))
            child = None
            if kind != Kind.PI:
                self.table[pid + 1] = Process(pid, stamp, "fixture")
                child = Generation(pid + 1, owner.started_at)
            members[kind] = StartedMember(owner, child)
            record = launch_records.Member(
                kind,
                uuid4().hex,
                pid,
                child.pid if child else pid,
                self.sid if harness != "codex" else None,
            )
            launch_records.started(launch, record, self.table)
        pin_launch(directory, self.attempt, ("worker", harness, token), members)
        self.people: list[JSON] = [{"kind": "agent", "handle": "worker", "route": self.sid}]
        self.binding_id = f"binding-{self.attempt}"
        self.report: JSON = {
            "protocol": 1,
            "bindingId": self.binding_id,
            "remoteHost": None,
            "running": True,
            "agent": harness,
            "session": {"id": self.sid},
            "process": {
                "pid": self.native,
                "host": "fixture-host",
                "startedAt": stamp.isoformat(),
            },
        }
        self.routes: list[JSON] = [
            {
                "session_id": self.sid,
                "agent": None,
                "harness": harness,
                "reachable": True,
                "route": {
                    "pi": "pi-extension",
                    "codex": "codex-app-server",
                    "claude": "claude-relay",
                }[harness],
            }
        ]
        self.you_from = "session"
        self.keys: list[str] = []
        self.retained: list[str] = []
        self.challenge = ""
        self.confirmation = "confirmed"
        self.target = self.sid

    def call(self, args: tuple[str, ...]) -> JSON:
        ok = {"schema_version": 1, "status": "ok"}
        canned: dict[tuple[str, ...], JSON] = {
            ("callboard", "who", "--json"): {
                **ok,
                "participants": self.people,
                "you": "worker",
                "you_from": self.you_from,
            },
            ("hooklinesinker", "sessions", "--json"): {
                "protocol": 1,
                "sessions": [self.report],
                "problems": [],
            },
            ("bellhop", "agents", "--json"): {**ok, "agents": []},
            ("bellhop", "whoami", "--json"): {
                **ok,
                "session": {"session_id": self.sid, "harness": self.harness, "agent": None},
            },
            ("bellhop", "sessions", "--session", self.sid, "--json"): {
                **ok,
                "sessions": self.routes,
                "warnings": ["stopped checking routes after 5s; 1 skipped"],
            },
        }
        if args in canned:
            return canned[args]
        if (
            len(args) == 5
            and args[:3] == ("hooklinesinker", "sessions", "retain")
            and args[4] == "--json"
        ):
            self.retained.append(args[3])
            return {"protocol": 1, "bindingId": args[3], "retained": True, "problems": []}
        rest = args[4:] if args[4] != "--from" else args[6:]
        assert (
            args[:3] == ("bellhop", "send", "--key")
            and rest[0] == self.sid
            and rest[2:] == ("--session-only", "--json")
        )
        self.keys.append(args[3])
        if args[3].startswith("startup-"):
            self.challenge = rest[1].split()[-1].removesuffix(".")
        return {
            **ok,
            "message": {
                "state": self.confirmation,
                "key": args[3],
                "target": {"kind": "session", "harness": self.harness, "session_id": self.target},
            },
        }

    def move_handle_to(self, sid: str) -> None:
        self.sid = sid
        self.people[0]["route"] = sid
        self.report["session"]["id"] = sid
        self.routes[0]["session_id"] = sid
        self.target = sid

    def check(self) -> Readiness:
        return check_readiness(self.directory, self.attempt, self.deadline, self.call)

    def answer(self) -> Readiness:
        return answer_startup(self.directory, self.attempt, self.challenge, self.call)


def ready_worker(worker: Worker, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(attempt_finish, "processes", lambda: worker.table)
    monkeypatch.setattr(attempt_exit, "processes", lambda *, timeout=3: worker.table)
    assert worker.check().state == "waiting"
    assert worker.answer().state == "ready"


def finish_worker(worker: Worker, monkeypatch: pytest.MonkeyPatch) -> str:
    ready_worker(worker, monkeypatch)
    report = FinishReport("dropped", "Withdrawn", {"decision": "fixture decision"})
    return finish_attempt(
        worker.directory,
        report,
        worker.call,
        lambda task: Completion(task, Dropped(task.lead, "fixture decision")),
    )


def request_shutdown(directory: Path, finish_receipt: str) -> ShutdownState:
    return close_spore(directory, finish_receipt, lambda: "lead")
