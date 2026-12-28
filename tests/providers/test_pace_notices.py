import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, time
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from slimemold import cli
from slimemold.commands import clock as cli_clock
from slimemold.providers import pace, pace_config, pace_notices, provider_started
from slimemold.providers.pace import Standing
from slimemold.providers.pace_notice_config import parse_notices
from slimemold.providers.pace_notices import Configuration, Day, Pacing
from slimemold.runtime.bindings import BINDINGS_FILE
from slimemold.runtime.events import Sink
from slimemold.runtime.self_exit import Process
from slimemold.scheduler.clock_io import JSON, ServiceError, Services
from slimemold.scheduler.journal import Journal
from slimemold.scheduler.tick import Dispatch, TickClock, tick

NOON = int(datetime(2027, 1, 15, 12, tzinfo=UTC).timestamp())
HOUR = 3600
DAY = Day(ZoneInfo("UTC"), time(5))


class Bellhop:
    def __init__(self) -> None:
        self.states: list[str] = []
        self.receipts: dict[str, JSON] = {}
        self.sends: list[tuple[str, str, str]] = []
        self.pushes: list[str] = []
        self.launches: dict[str, str] = {}

    def call(self, tool: str, action: str, *args: str) -> JSON:
        assert tool == "bellhop"
        match action:
            case "send":
                return self.send(args)
            case "status":
                return {"messages": [row for row in self.receipts.values() if row["id"] in args]}
            case "agents":
                return {
                    "agents": [
                        {
                            "agent": agent,
                            "configured": True,
                            "harness": "claude",
                            "binding": {"state": "live", "session_id": agent, "cause": cause}
                            if (cause := self.launches.get(agent))
                            else None,
                        }
                        for agent in ("monitor", "other")
                    ]
                }
            case "sessions":
                return {
                    "sessions": [
                        {"session_id": name, "agent": name, "harness": "claude", "reachable": True}
                        for name in self.launches
                    ]
                }
            case "launch":
                self.launches[args[0]] = args[args.index("--cause") + 1]
                return {}
        pytest.fail(f"unexpected call: {(tool, action, *args)}")

    def send(self, args: tuple[str, ...]) -> JSON:
        exact, session, text, urgency, idle, keyed, key, *sender = args
        assert (exact, urgency, idle, keyed) == ("--session-only", "--urgency", "idle", "--key")
        assert sender in ([], ["--from", "slimemold-clock"])
        self.sends.append((session, text, key))
        if key in self.receipts:
            return {"message": self.receipts[key]}
        state = self.states.pop(0) if self.states else "sent"
        message = {
            "id": f"bh_{len(self.receipts) + 1:012x}",
            "key": key,
            "target": {"kind": "session", "session_id": session},
            "state": "sent" if state == "lost" else state,
        }
        self.receipts[key] = message
        if message["state"] == "sent":
            self.pushes.append(session)
        if state == "lost":
            raise ServiceError("Bellhop timed out after accepting the message")
        if state == "failed":
            raise ServiceError("push failed", {"message": message})
        return {"message": message}


class Clock:
    def __init__(self, path: Path, patch: pytest.MonkeyPatch) -> None:
        self.config = path / "config"
        self.state = path / "state"
        self.schedule = path / "schedule.jsonl"
        self.schedule.touch()
        self.store = path / BINDINGS_FILE
        self.store.parent.mkdir()
        with closing(sqlite3.connect(self.store)) as db, db:
            db.executescript(
                "CREATE TABLE meta (key, value); INSERT INTO meta VALUES ('schema_version', '4');"
                "CREATE TABLE bindings (agent PRIMARY KEY, harness, session_id, state, tmux_target,"
                " pid, app_server_pid, process_started_at);"
            )
        self.store.chmod(0o600)
        self.bellhop = Bellhop()
        self.processes: dict[int, Process] = {}
        self.figure = Standing(
            "anthropic", "ok", True, 12.0, 2.0, NOON + 2 * 24 * HOUR, NOON, None, None
        )
        self.next_room: float | None = self.figure.room
        self.paused = False
        self.allowed = frozenset({"alder", "birch", "cedar", "monitor", "other"})
        patch.setattr(pace_notices, "processes", lambda: self.processes)
        patch.setattr(Services, "call", lambda _self, *args, **_kwargs: self.bellhop.call(*args))
        self.services = Services({"XDG_STATE_HOME": str(path)}, self.allowed, self.config)

    def bind(self, agent: str, harness: str, session: str, pid: int) -> None:
        started = datetime.fromtimestamp(NOON - 60 + pid, UTC)
        self.processes[pid] = Process(1, started, harness)
        with closing(sqlite3.connect(self.store)) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO bindings VALUES (?, ?, ?, 'live', NULL, ?, ?, ?)",
                (
                    agent,
                    harness,
                    session,
                    None if harness == "codex" else pid,
                    pid if harness == "codex" else None,
                    started.isoformat(),
                ),
            )

    def pacing(self, **config: object) -> Pacing:
        return Pacing(
            parse_notices(config),
            self.config,
            self.state,
            self.services,
            self.allowed,
            lambda _: {self.figure.subscription: self.figure},
            lambda *_: self.next_room,
            lambda: self.paused,
            DAY,
        )

    def tick(self, at: float = NOON, /, *, apply: bool = True, **config: object) -> list[JSON]:
        events: list[JSON] = []
        assert (
            tick(
                self.schedule,
                Dispatch(Journal(self.state), self.services, pacing=self.pacing(**config)),
                TickClock(lambda: at, lambda stamp: datetime.fromtimestamp(stamp, UTC)),
                apply=apply,
                sink=Sink(lambda line: events.append(json.loads(line))),
            )
            == 0
        )
        return events

    def work_at_noon(self, *names: str) -> None:
        self.schedule.write_text(
            "".join(
                json.dumps({"agent": name, "action": "launch", "cron": "0 12 * * *"}) + "\n"
                for name in names
            )
        )


@pytest.fixture
def clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Clock:
    return Clock(tmp_path, monkeypatch)


def notices(events: list[JSON], status: str) -> list[tuple[str, str]]:
    return [
        (row["target"], row["level"])
        for row in events
        if row["event"] == "pace-notice" and row["status"] == status
    ]


@pytest.mark.parametrize(("level", "room"), [("stop", -14.1), ("ok", 1.0)])
def test_two_changes_over_one_day_across_clock_restarts(
    clock: Clock, level: str, room: float
) -> None:
    clock.bind("alder", "claude", "session-a", 12)
    clock.bind("birch", "pi", "session-b", 13)
    provider_started.save(
        clock.config, {"birch": [(NOON - 500, "anthropic"), (NOON - 20, "openai")]}
    )
    assert notices(clock.tick(), "sent") == []
    clock.figure = replace(clock.figure, level="slow", room=-2.5)
    clock.next_room = 11.8
    preview = clock.tick(NOON + HOUR, apply=False, slow="Work through urgent items.")
    assert notices(preview, "preview") == [("alder", "slow"), ("birch", "slow")]
    assert preview[0]["text"] == (
        "The anthropic subscription is at slow and it is 2.5 percentage points over its weekly share. "
        "The next chance for that to change is at the next share increase on 2027-01-16 at 05:00 UTC. "
        "Work through urgent items."
    )
    assert not (clock.state / pace_notices.NAME).exists()
    assert notices(clock.tick(NOON + HOUR), "sent") == [("alder", "slow"), ("birch", "slow")]
    clock.tick(NOON + 2 * HOUR)
    clock.figure = replace(clock.figure, level="stop", known=False, room=None)
    clock.tick(NOON + 3 * HOUR)
    clock.figure = replace(clock.figure, level=level, known=True, room=room)
    assert notices(clock.tick(NOON + 8 * HOUR), "sent") == [("alder", level), ("birch", level)]
    clock.tick(NOON + 9 * HOUR)
    assert [entry[0] for entry in clock.bellhop.sends] == ["session-a", "session-b"] * 2


@pytest.mark.parametrize("level", ["slow", "stop"])
def test_new_launch_of_a_session_gets_one_notice(clock: Clock, level: str) -> None:
    clock.figure = replace(clock.figure, level=level, room=-15.0)
    clock.tick()
    clock.bind("alder", "claude", "session-a", 12)
    assert notices(clock.tick(), "sent") == [("alder", level)]
    clock.tick()
    clock.bind("alder", "claude", "session-a", 13)
    assert notices(clock.tick(), "sent") == [("alder", level)]
    clock.tick()
    assert clock.bellhop.pushes == ["session-a", "session-a"]


@pytest.mark.parametrize("first", ["failed", "lost", "pending"])
def test_retry_or_follow_receipt_without_duplicate_delivery(clock: Clock, first: str) -> None:
    clock.bind("alder", "claude", "session-a", 12)
    clock.figure = replace(clock.figure, level="slow", room=-1.0)
    clock.bellhop.states = [first]
    clock.tick()
    if first == "pending":
        assert notices(clock.tick(apply=False), "pending") == [("alder", "slow")]
        clock.tick()
        assert len(clock.bellhop.sends) == 1
        next(iter(clock.bellhop.receipts.values()))["state"] = "failed"
        assert notices(clock.tick(), "failed") == [("alder", "slow")]
    assert notices(clock.tick(), "sent") == [("alder", "slow")]
    clock.tick()
    assert clock.bellhop.pushes == ["session-a"]
    first_send, retry = clock.bellhop.sends
    assert (retry == first_send) == (first == "lost")


def test_uncertain_pi_exempt_unlisted_and_stopped_agents_are_left_out(clock: Clock) -> None:
    clock.bind("alder", "pi", "pi-unknown", 12)
    clock.bind("birch", "claude", "exempt-session", 13)
    clock.bind("not-listed", "claude", "outside-list", 14)
    clock.figure = replace(clock.figure, level="stop", room=-15.0)
    events = clock.tick(exempt=["birch"])
    assert events[0] == {
        "event": "pace-notice",
        "target": "alder",
        "session_id": "pi-unknown",
        "status": "ignored",
        "reason": "session subscription could not be verified",
        "at": NOON,
    }
    assert [row["event"] for row in clock.tick(exempt=["birch"])] == ["tick"]
    clock.bind("not-listed", "pi", "pi-unknown", 14)
    changed = clock.tick(exempt=["birch"])[0]
    assert (changed["session_id"], changed["status"], changed["reason"]) == (
        "pi-unknown",
        "ignored",
        "running session could not be verified",
    )
    clock.bind("not-listed", "claude", "outside-list", 14)
    assert clock.tick(exempt=["birch"])[0] == events[0]
    assert clock.bellhop.sends == []


def test_a_pause_withholds_unread_notices_until_the_next_tick(clock: Clock) -> None:
    clock.bind("alder", "claude", "session-a", 12)
    clock.figure = replace(clock.figure, level="slow", room=-1.0)
    clock.paused = True
    clock.tick()
    clock.paused = False
    assert notices(clock.tick(), "sent") == [("alder", "slow")]
    assert clock.bellhop.pushes == ["session-a"]


@pytest.mark.parametrize(("known", "pin"), [(True, None), (False, NOON + HOUR)])
def test_stop_holds_only_a_named_launch(clock: Clock, known: bool, pin: int | None) -> None:
    clock.work_at_noon("monitor", "other")
    provider_started.save(
        clock.config, {name: [(NOON, "anthropic")] for name in ("monitor", "other")}
    )
    clock.figure = replace(clock.figure, level="stop", known=known, room=None, pinned_until=pin)
    settings = {"skip_at_stop": ["monitor", "other"], "exempt": ["other"]}
    for apply in (False, True):
        held = clock.tick(apply=apply, **settings)[0]
        assert (held["key"], held["status"], held["reason"]) == (
            "monitor__20270115-1200",
            "deferred",
            "anthropic subscription is at stop",
        )
    assert list(clock.bellhop.launches) == ["other"]
    assert clock.bellhop.sends == []


def test_scheduled_start_receives_its_notice_in_the_same_tick(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock.work_at_noon("monitor")
    clock.figure = replace(clock.figure, level="slow", room=-1)

    def call(_services: Services, tool: str, action: str, *args: str, timeout: float = 12) -> JSON:
        response = clock.bellhop.call(tool, action, *args)
        if action == "launch":
            clock.bind("monitor", "claude", "monitor", 12)
        return response

    monkeypatch.setattr(Services, "call", call)
    events = clock.tick(skip_at_stop=["monitor"])
    assert (events[0]["status"], events[0]["session_id"]) == ("fired", "monitor")
    assert notices(events, "sent") == [("monitor", "slow")]
    assert clock.bellhop.pushes == ["monitor"]


def test_unknown_stop_permits_a_scheduled_launch(clock: Clock) -> None:
    clock.work_at_noon("monitor")
    provider_started.save(clock.config, {"monitor": [(NOON - 600, "anthropic")]})
    clock.figure = replace(clock.figure, level="stop", known=False, room=None)
    fired = clock.tick(skip_at_stop=["monitor"])[0]
    assert (fired["status"], fired["session_id"]) == ("fired", "monitor")


def test_pin_can_send_with_an_unknown_figure_and_reset_can_come_first(clock: Clock) -> None:
    clock.bind("alder", "claude", "session-a", 12)
    clock.figure = replace(
        clock.figure, level="slow", known=False, room=None, pinned_until=NOON + HOUR
    )
    clock.next_room = None
    clock.tick()
    assert "weekly usage is unknown" in clock.bellhop.sends[0][1]
    assert "pin expires at 2027-01-15 at 13:00 UTC" in clock.bellhop.sends[0][1]
    clock.figure = replace(
        clock.figure,
        level="stop",
        known=True,
        room=-16,
        resets_at=NOON + 2 * HOUR,
        pinned_until=None,
    )
    clock.tick(NOON + HOUR)
    assert "at the reset on 2027-01-15 at 14:00 UTC" in clock.bellhop.sends[1][1]


def test_clock_enables_notices_only_with_the_table(
    clock: Clock,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock.bind("alder", "claude", "session-a", 12)
    clock.config.mkdir()
    sync = clock.config / "config.toml"
    sync.write_text(
        'agents_dir = "agents"\nprompt_dir = "prompts"\nwrapper_dir = "wrap"\n'
        'bellhop_config = "../bellhop/config.toml"\ndefault_cwd = "work"\n'
        'schedule_file = "../schedule.jsonl"\nclock_recipients = ["alder"]\n[homes]\n'
    )
    config = clock.config / "pace.toml"
    figures = (
        '[subscriptions.anthropic]\nprovider = "claude"\naccount = "sample"\nweekly = "week"\n'
    )
    config.write_text(figures)
    pace.set_pin(clock.state, "anthropic", pace.Pin("slow", NOON + HOUR))
    monkeypatch.setenv("XDG_STATE_HOME", str(clock.store.parent.parent))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(clock.config.parent))
    monkeypatch.setattr(pace_notices, "paused", lambda **_: False)
    monkeypatch.setattr(cli_clock, "tick", partial(tick, clock=TickClock(lambda: NOON)))

    command = ["tick", "--config", str(sync), "--state-dir", str(clock.state)]
    assert cli.main([*command, "--apply"]) == 0
    assert [json.loads(line)["event"] for line in capsys.readouterr().out.splitlines()] == ["tick"]
    assert not (clock.state / pace_notices.NAME).exists()

    config.write_text(figures + "[notices]\n")
    assert cli.main(command) == 0
    assert notices(
        [json.loads(line) for line in capsys.readouterr().out.splitlines()], "preview"
    ) == [("alder", "slow")]
    assert cli.main([*command, "--apply"]) == 0
    assert notices([json.loads(line) for line in capsys.readouterr().out.splitlines()], "sent") == [
        ("alder", "slow")
    ]
    assert clock.bellhop.pushes == ["session-a"]


def test_configuration_errors_are_reported_on_change(clock: Clock) -> None:
    reports: list[dict[str, object]] = []
    first, second = "unreadable pace settings", "pace.toml notices must be a table"
    preview = Configuration(clock.state, first)
    preview.notices(NOON, reports.append, apply=False)
    assert [row["reason"] for row in reports] == [first]
    reports.clear()
    for reason in (first, first, second, second, None, first):
        Configuration(clock.state, reason).notices(NOON, reports.append, apply=True)
    assert [row["reason"] for row in reports] == [first, second, first]


@pytest.mark.parametrize("value", [False, {"low": "x"}, {"slow": " "}, {"exempt": "other"}])
def test_bad_notice_settings_are_rejected(value: object) -> None:
    with pytest.raises(ValueError, match=r"pace\.toml"):
        parse_notices(value)


def test_notice_words_name_monthly_share_when_monthly_window_decided() -> None:
    standing = Standing("gold", "slow", True, 20.0, -3.5, None, None, None, None, "monthly")
    text = pace_notices.words(standing, "tomorrow", "Slow down.")
    assert "3.5 percentage points over its monthly share" in text


def test_next_change_reports_reset_on_last_day_of_monthly_window() -> None:
    settings = pace_config.parse_settings(
        'zone = "UTC"\n[subscriptions.gold]\nprovider = "opencode-go"\n'
        'account = "a"\nmonthly = "monthly"\n'
    )
    now = datetime(2027, 1, 31, 12, 0, tzinfo=UTC).timestamp()
    reset = int(datetime(2027, 2, 1, 10, 0, tzinfo=UTC).timestamp())
    standing = Standing("gold", "slow", True, 100.0, 0.0, reset, int(now), None, None, "monthly")
    next_room = pace.room_after_next_day(standing, settings, now)
    assert next_room == standing.room
    change = pace_notices.Day(settings.zone, settings.day_start).next_change(
        standing, next_room, now
    )
    assert change == "at the reset on 2027-02-01 at 10:00 UTC"
