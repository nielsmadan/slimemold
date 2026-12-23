import argparse
import json
import os
import pwd
import sqlite3
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Never
from uuid import uuid4

from slimemold import attempt_origin, retirement_record, service_policy
from slimemold.attempt_origin import ownership, require_private_directory
from slimemold.attempt_origin_shutdown import Action, Input, Kind, shutdown
from slimemold.attempt_start import FleetLauncher, Profile, start_for_readiness
from slimemold.dispatch import Request, begin_attempt, record_request, table_exists, transaction
from slimemold.origin_observer import Budget, Handoff, OriginObserver, OriginProgram, Ready
from slimemold.origin_terminal import Identity, Pane
from slimemold.private_terminal import OwnedTerminal

BOOTSTRAP = (
    "import os,runpy,sys; from pathlib import Path; "
    'runpy.run_path(sys.argv[1])["main"](sys.argv[2:],os.environ,Path(os.environ["HOME"]))'
)
MODES = ("ordinary", "missing-ack", "invalid-ack", "loss-before-ack", "loss-after-ack")


def reject(*_args: object) -> Never:
    raise AssertionError("the fixture must not use legacy spawn or prepare a recovery launcher")


def write(path: Path, payload: object) -> None:
    with path.open("x", encoding="utf-8") as stream:
        json.dump(payload, stream, indent=2)
        stream.write("\n")


class FixtureObserver(OriginObserver):
    terminal: OwnedTerminal | None = None

    def configure(self, evidence: Path, mode: str) -> None:
        self.evidence = evidence
        self.mode = mode

    def _owned_terminal(
        self, argv: tuple[str, ...], sock: Path, name: str, deadline: float | None = None
    ) -> OwnedTerminal:
        self.terminal = super()._owned_terminal(argv, sock, name, deadline)
        return self.terminal

    def _observe(
        self,
        handoff: Handoff,
        directory: int,
        argv: tuple[str, ...],
        budget: Budget,
        pane: Callable[[], Pane],
    ) -> Identity | None:
        terminal = self.terminal
        assert terminal is not None
        pane()
        write(
            self.evidence / "terminal.json",
            {
                "server": terminal.root.pid,
                "socket_id": terminal.source,
                "socket": str(self.socket),
            },
        )
        return super()._observe(handoff, directory, argv, budget, pane)

    def _acknowledge(
        self,
        handoff: Handoff,
        directory: int,
        ready: Ready,
        waiting: Callable[[], bool],
        budget: Budget,
    ) -> bool:
        (self.evidence / "before-ack").touch()
        match self.mode:
            case "loss-before-ack":
                os._exit(41)
            case "missing-ack":
                while budget.remaining():
                    time.sleep(min(0.025, budget.remaining()))
                return False
            case "invalid-ack":
                if not handoff.publish(directory, b"{}\n", waiting):
                    raise AssertionError("invalid-ack test did not publish its fault")
                return False
        acked = super()._acknowledge(handoff, directory, ready, waiting, budget)
        if acked:
            (self.evidence / "after-ack").touch()
            if self.mode == "loss-after-ack":
                os._exit(42)
        return acked


def inside(home: Path, path: Path) -> Path:
    resolved = path.resolve()
    if not path.is_absolute() or not resolved.is_relative_to(home):
        raise ValueError("expected a path in the private fixture home")
    return resolved


def clock(home: Path) -> tuple[Path, Path]:
    state = inside(home, Path(os.environ.get("XDG_STATE_HOME", str(home / "state"))))
    return state, inside(home, state / "slimemold/clock")


def start(args: argparse.Namespace, home: Path, evidence: Path) -> object:
    state_home, directory = clock(home)
    app = inside(home, args.app_home)
    env = {
        "HOME": str(home),
        "XDG_STATE_HOME": str(state_home),
        "PATH": os.environ["PATH"],
        "TMPDIR": str(home),
        "TERM": "xterm-256color",
    }
    if not all(Path(path).is_absolute() for path in env["PATH"].split(os.pathsep)):
        raise ValueError("expected an explicit fixture PATH")
    for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "BELLHOP_RUNTIME_DIR"):
        if key in os.environ:
            env[key] = str(inside(home, Path(os.environ[key])))
    launcher = args.launcher.resolve(strict=True)
    observer = FixtureObserver(
        directory,
        home,
        env,
        home / "origin.sock",
        OriginProgram(
            launcher,
            (str(args.python), "-I", "-S", "-c", BOOTSTRAP, str(launcher)),
            args.python_image or args.python,
            args.native,
            app,
        ),
    )
    observer.configure(evidence, args.mode)
    receipt = record_request(
        directory,
        Request(
            "fixture",
            "native-origin",
            "fixture-lead",
            "native",
            inside(home, args.brief_file).read_text(encoding="utf-8"),
        ),
    )
    attempt = begin_attempt(directory, receipt).id
    role = inside(home, home / "spores" / "fixture" / f"spore-{attempt}.md")
    role.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    role.write_bytes(inside(home, args.role).read_bytes())
    destination = directory / "attempt-origins" / f"{attempt}.json"
    write(
        evidence / "request.json",
        {
            "receipt": receipt,
            "attempt": attempt,
            "destination": str(destination),
            "deadline": args.deadline,
        },
    )
    service_policy.installed_start_decision = lambda: service_policy.StartDecision(
        "allowed", "synthetic start policy"
    )
    source = FleetLauncher(
        {"native": Profile("antigravity", args.model, args.effort)},
        role,
        home,
        reject,
        observe_origin=observer,
    )
    result = start_for_readiness(
        directory, receipt, source, deadline=args.deadline, origin_only=True
    )
    payload = asdict(result)
    write(evidence / "start.json", payload)
    return payload


def recover(args: argparse.Namespace, home: Path, evidence: Path) -> object:
    request = json.loads((evidence / "request.json").read_bytes())
    return asdict(
        start_for_readiness(
            clock(home)[1],
            request["receipt"],
            reject,
            deadline=args.deadline,
            origin_only=True,
        )
    )


def check_ownership(home: Path, evidence: Path) -> object:
    attempt = json.loads((evidence / "request.json").read_bytes())["attempt"]
    env = {"HOME": str(home), "PATH": os.environ["PATH"], "TMPDIR": str(home)}
    if not all(Path(path).is_absolute() for path in env["PATH"].split(os.pathsep)):
        raise ValueError("expected an explicit fixture PATH")
    return {
        "attempt_id": attempt,
        "ownership": ownership(clock(home)[1], attempt, home / "origin.sock", env),
    }


def fixture_attempt(evidence: Path) -> str:
    attempt: str = json.loads((evidence / "request.json").read_bytes())["attempt"]
    return attempt


def seed_finish(home: Path, evidence: Path) -> object:
    attempt = fixture_attempt(evidence)
    with transaction(clock(home)[1], initialize=False) as db:
        origin = attempt_origin.stored(db, attempt)
        if origin is None or origin.session is None:
            raise ValueError("synthetic finish needs a bound origin")
        retirement_record.require_not_retired(db, attempt)
        db.execute(
            "CREATE TABLE IF NOT EXISTS fixture_accepted_finishes ("
            "attempt_id TEXT PRIMARY KEY REFERENCES attempt_origin_starts(attempt_id),"
            "receipt TEXT NOT NULL UNIQUE) STRICT"
        )
        db.execute(
            "INSERT INTO fixture_accepted_finishes VALUES (?,?) ON CONFLICT(attempt_id) DO NOTHING",
            (attempt, uuid4().hex),
        )
        return {"finish_receipt": accepted_finish(db, attempt)}


def accepted_finish(db: sqlite3.Connection, attempt: str) -> str | None:
    if not table_exists(db, "fixture_accepted_finishes"):
        return None
    row = db.execute(
        "SELECT receipt FROM fixture_accepted_finishes WHERE attempt_id=?", (attempt,)
    ).fetchone()
    return str(row[0]) if row is not None else None


def stopped(events: list[dict[str, object]], root: object) -> bool:
    if not events or not isinstance(root, str):
        return False
    last = events[-1]
    if (
        last.get("event") != "Stop"
        or last.get("session") != root
        or last.get("root") != root
        or last.get("idle") is not True
        or not last.get("binding")
    ):
        return False
    prior = next((event for event in reversed(events[:-1]) if event.get("session") == root), {})
    invocation = prior.get("invocation")
    return (
        prior.get("event") == "PreInvocation"
        and prior.get("root") == root
        and prior.get("binding") == last.get("binding")
        and type(invocation) is int
        and invocation >= 0
    )


def all_turns_idle(events: list[dict[str, object]]) -> bool:
    active: set[tuple[str, str, str]] = set()
    for event in events:
        session, root, binding = event.get("session"), event.get("root"), event.get("binding")
        if (
            not isinstance(session, str)
            or not isinstance(root, str)
            or not isinstance(binding, str)
        ):
            return False
        key = (session, root, binding)
        if event.get("event") == "PreInvocation":
            active.add(key)
        elif event.get("event") == "Stop" and event.get("idle") is True:
            active.discard(key)
    return not active


def input_idle(events: list[dict[str, object]], after_event: int) -> bool:
    return (
        bool(events)
        and all_turns_idle(events)
        and stopped(events[after_event:], events[-1].get("root"))
    )


def lifecycle(args: argparse.Namespace, home: Path, evidence: Path, kind: Kind) -> object:
    directory = clock(home)[1]
    attempt = fixture_attempt(evidence)
    with transaction(directory, initialize=False, read_only=True) as db:
        origin = attempt_origin.stored(db, attempt)
    if origin is None:
        raise ValueError("missing fixture origin")
    if args.after_event < 0:
        raise ValueError("expected a nonnegative fixture activity offset")

    def activity() -> tuple[list[dict[str, object]], bool]:
        try:
            with (evidence / "activity.jsonl").open("rb") as stream:
                raw = stream.read(65537)
            if len(raw) > 65536:
                return [], False
            events = [json.loads(row) for row in raw.splitlines()]
            matches = origin.process is not None and all(
                row.get("pid") == origin.process.pid
                and row.get("started_at") == origin.process.started_at
                for row in events
            )
            return events, matches
        except (OSError, ValueError, AttributeError):
            return [], False

    def idle() -> bool:
        events, matches = activity()
        return matches and input_idle(events, args.after_event)

    events, matches = activity()
    settled = matches and stopped(events[args.after_event :], origin.session)
    env = {"HOME": str(home), "PATH": os.environ["PATH"], "TMPDIR": str(home)}
    if not all(Path(path).is_absolute() for path in env["PATH"].split(os.pathsep)):
        raise ValueError("expected an explicit fixture PATH")
    result = shutdown(
        directory,
        Action(attempt, kind, getattr(args, "finish_receipt", None)),
        lambda: args.lead,
        Input(home / "origin.sock", env, idle),
        accepted_finish,
    )
    return {**asdict(result), "original_settlement": "settled" if settled else "unverified"}


def main() -> None:
    parser = argparse.ArgumentParser(description="Disposable origin-only controller fixture")
    commands = parser.add_subparsers(dest="command", required=True)
    launch = commands.add_parser("start")
    recovery = commands.add_parser("recover")
    commands.add_parser("ownership")
    commands.add_parser("seed-finish")
    close = commands.add_parser("close")
    close.add_argument("--finish-receipt", required=True)
    for command in (close, commands.add_parser("retire")):
        command.add_argument("--after-event", type=int, default=0)
        command.add_argument("--lead", default="fixture-lead")
    for command in commands.choices.values():
        command.add_argument("--home", type=Path, required=True)
    for command in (launch, recovery):
        command.add_argument("--deadline", type=int, required=True)
    for option in ("app-home", "launcher", "python", "native", "role", "brief-file"):
        launch.add_argument(f"--{option}", type=Path, required=True)
    launch.add_argument("--python-image", type=Path)
    launch.add_argument("--model", required=True)
    launch.add_argument("--effort", required=True)
    launch.add_argument("--mode", choices=MODES, default=MODES[0])
    args = parser.parse_args()
    require_private_directory(args.home.lstat())
    home = args.home.resolve(strict=True)
    if (
        home != Path(os.environ["HOME"]).resolve()
        or home == Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    ):
        parser.error("set HOME to an isolated, private fixture directory")
    evidence = inside(home, home / "origin-evidence")
    if args.command == "start":
        evidence.mkdir(mode=0o700)
        payload = start(args, home, evidence)
    elif args.command == "recover":
        payload = recover(args, home, evidence)
    elif args.command == "seed-finish":
        payload = seed_finish(home, evidence)
    elif args.command in ("close", "retire"):
        try:
            payload = lifecycle(args, home, evidence, args.command)
        except (OSError, sqlite3.Error, ValueError) as exc:
            parser.error(str(exc))
    else:
        payload = check_ownership(home, evidence)
    print(json.dumps(payload))


if __name__ == "__main__":
    main()
