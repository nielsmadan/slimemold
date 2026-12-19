from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from uuid import UUID

from slimemold.attempt_snapshot import Snapshot, Version
from slimemold.callboard_routes import Roster
from slimemold.clock_io import JSON
from slimemold.leftover_sessions import StoreVersion
from slimemold.poll_worker import Ledger, key
from slimemold.poll_worker_send import Reach
from slimemold.self_exit import Process

ATTEMPT = "ab" * 16
SID = str(UUID(ATTEMPT))
HANDLE = f"spore-{ATTEMPT}"
MEMBER = "cd" * 16
NONCE = "ef" * 16
KEY = key(NONCE)
START = datetime(2026, 1, 1, tzinfo=UTC)
WRITTEN = "bh_0123456789ab"


@dataclass(frozen=True)
class Board(Roster):
    same: Callable[[], bool] = lambda: True

    def unchanged(self) -> bool:
        return self.same()


def row(**changes: object) -> JSON:
    base: JSON = {
        "attempt": ATTEMPT,
        "lead": "lead",
        "state": "live",
        "dropped": False,
        "start_marked": False,
        "start": None,
        "readiness": "verified",
        "readiness_deadline": 100,
        "launch_key": [HANDLE, "pi", ATTEMPT],
        "native_session_id": SID,
        "members": {
            "pi": {
                "member_id": MEMBER,
                "child": None,
                "owner": {"pid": 100, "started_at": int(START.timestamp())},
            }
        },
        "pulls": [{"repo": "o/n", "number": 7}],
    }
    return {**base, **changes}


def snap(*rows: JSON, revision: int = 3) -> Snapshot:
    return {"version": {"incarnation": "1:2", "revision": revision}, "attempts": list(rows)}


def message(state: str, **changes: object) -> JSON:
    base: JSON = {
        "id": WRITTEN,
        "key": KEY,
        "state": state,
        "detail": None,
        "target": {"kind": "session", "session_id": SID},
    }
    return {**base, **changes}


def ok(**more: object) -> JSON:
    return {"schema_version": 1, "status": "ok", "warnings": [], **more}


@dataclass
class Field:
    snapshot: Snapshot | None = field(default_factory=lambda: snap(row()))
    version: Version | None = field(default_factory=lambda: snap()["version"])
    routes: Mapping[str, str] | None = field(default_factory=lambda: {HANDLE: SID})
    same: bool = True
    table: dict[int, Process] = field(default_factory=lambda: {100: Process(1, START, "pi")})
    native: list[JSON] = field(
        default_factory=lambda: [
            {
                "agent": "pi",
                "running": True,
                "remoteHost": None,
                "protocol": 1,
                "process": {"pid": 100, "startedAt": START.isoformat()},
                "session": {"id": SID},
            }
        ]
    )
    agents: list[JSON] = field(default_factory=list)
    sessions: list[JSON] = field(
        default_factory=lambda: [
            {
                "session_id": SID,
                "harness": "pi",
                "agent": None,
                "reachable": True,
                "route": "pi-extension",
            }
        ]
    )
    reply: JSON | Exception = field(default_factory=lambda: ok(message=message("sent")))
    receipt: JSON | Exception = field(default_factory=lambda: ok(messages=[message("sent")]))
    probes: list[tuple[str, ...]] = field(default_factory=list)
    sends: list[tuple[str, str, str]] = field(default_factory=list)
    asked: list[str] = field(default_factory=list)
    kept: list[Ledger] = field(default_factory=list)
    reads: int = 0
    made: int = 0
    broken: Exception | None = None
    stop: str | None = None
    unwritable: Exception | None = None
    lost_roster: Exception | None = None
    lost_table: Exception | None = None
    on_probe: object = None
    on_send: object = None

    def call(self, args: tuple[str, ...]) -> JSON:
        self.probes.append(args)
        if callable(self.on_probe):
            self.on_probe()
        if self.broken:
            raise self.broken
        return {
            ("hooklinesinker", "sessions"): {
                "protocol": 1,
                "problems": [],
                "sessions": self.native,
            },
            ("bellhop", "agents"): ok(agents=self.agents),
            ("bellhop", "sessions"): ok(sessions=self.sessions),
        }[args[0], args[1]]

    def send(self, session: str, text: str, key: str) -> JSON:
        self.sends.append((session, text, key))
        if callable(self.on_send):
            self.on_send()
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    def status(self, written: str) -> JSON:
        self.asked.append(written)
        if isinstance(self.receipt, Exception):
            raise self.receipt
        return self.receipt

    def roster(self) -> Roster | None:
        if self.lost_roster:
            raise self.lost_roster
        if self.routes is None:
            return None
        return Board(Path("unused"), cast(StoreVersion, None), self.routes, lambda: self.same)

    def processes(self) -> Mapping[int, Process]:
        if self.lost_table:
            raise self.lost_table
        return self.table

    def keep(self, ledger: Ledger) -> None:
        if self.unwritable:
            raise self.unwritable
        self.kept.append(ledger)

    def nonce(self) -> str:
        self.made += 1
        return NONCE if self.made == 1 else f"{self.made:032x}"

    def reach(self) -> Reach:
        return Reach(
            call=self.call,
            send=self.send,
            status=self.status,
            version=lambda: self.version,
            roster=self.roster,
            table=self.processes,
            stopped=lambda: self.stop,
            nonce=self.nonce,
            keep=self.keep,
        )
