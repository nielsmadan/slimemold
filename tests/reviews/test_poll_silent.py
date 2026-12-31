import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from fixtures.poll_worker_fixture import ATTEMPT, MEMBER, START, Field, ok
from fixtures.provider_fixture import record, waits
from reviews.test_poll_idle import SYNC
from reviews.test_poll_send import World
from slimemold import cli
from slimemold.commands import common as _cmd_common
from slimemold.config import service_policy
from slimemold.fleet_cycle import restart_record
from slimemold.providers import pace, pace_config, provider_started
from slimemold.reviews import poll_idle, poll_silent
from slimemold.runtime.bindings import BINDINGS_FILE
from slimemold.runtime.launch_records import Kind
from slimemold.runtime.self_exit import Process
from slimemold.scheduler.clock_io import ServiceError, Services
from slimemold.scheduler.journal import Intent, Journal
from slimemold.scheduler.schedule import Cron, Job
from slimemold.spores import (
    attempt_members,
    attempt_origin,
    attempt_origin_acceptance,
    attempt_readiness,
    attempt_receipt,
    dispatch,
    retirement_record,
)

NOW = 1_800_000_000
ATTEMPT_2 = "bc" * 16
ATTEMPT_3 = "cd" * 16
SID_2 = str(UUID(ATTEMPT_2))
PACE_TOML = """
zone = "UTC"
max_age_minutes = 60

[subscriptions.sub-a]
provider = "prov-a"
account = "acct-a"
weekly = "week"
short = "short"

[subscriptions.sub-b]
provider = "prov-b"
account = "acct-b"
weekly = "week"
short = "short"
"""


def _init_dispatch(directory: Path) -> sqlite3.Connection:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    path = directory / dispatch.NAME
    if not path.exists():
        os.close(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600))
    db = sqlite3.connect(path)
    db.execute("PRAGMA foreign_keys = ON")
    if db.execute("PRAGMA user_version").fetchone()[0] == 0:
        for ddl in (
            dispatch.SCHEMA,
            dispatch.ATTEMPTS_SCHEMA,
            dispatch.CHOICES_SCHEMA,
            attempt_members.LAUNCHES,
            attempt_members.PROCESSES,
            attempt_readiness.SCHEMA,
            attempt_origin.SCHEMA,
            attempt_receipt.SCHEMA,
            (
                "CREATE TABLE attempt_pulls ("
                "attempt_id TEXT NOT NULL REFERENCES attempts(attempt_id), "
                "repo TEXT NOT NULL, number INTEGER NOT NULL, "
                "PRIMARY KEY (attempt_id, repo, number)) STRICT"
            ),
        ):
            db.execute(ddl)
        db.execute("PRAGMA user_version = 1")
    return db


def add_attempt(  # noqa: PLR0913
    directory: Path,
    *,
    attempt_id: str = ATTEMPT,
    task: str = "task",
    lead: str = "lead",
    harness: str = "pi",
    pid: int = 100,
    origin: bool = False,
    subscription: str | None = "sub-a",
    pulls: tuple[tuple[str, int], ...] = (),
    accepted: bool = False,
    retired: bool = False,
) -> str:
    sid, stamp, receipt = str(UUID(attempt_id)), int(START.timestamp()), attempt_id[::-1]
    with closing(_init_dispatch(directory)) as db, db:
        db.execute(
            "INSERT INTO requests VALUES ('project',?,?,?, 'brief',?)",
            (task, lead, "worker-mid", receipt),
        )
        db.execute("INSERT INTO attempts VALUES (?,?)", (receipt, attempt_id))
        if subscription is not None:
            db.execute(
                "INSERT INTO request_choices VALUES (?,'mid',?,'normal','room')",
                (receipt, subscription),
            )
        if origin:
            db.execute(
                "INSERT INTO attempt_origin_starts VALUES (?,?,?,?,?,?,?,?,NULL)",
                (
                    attempt_id,
                    f"spore-{attempt_id}",
                    harness,
                    attempt_id,
                    stamp + 300,
                    pid,
                    stamp,
                    sid,
                ),
            )
            db.execute(
                "INSERT INTO attempt_receipt_exchanges VALUES (?,?,?,'present',1,1,NULL)",
                (attempt_id, f"ch-{attempt_id}", f"bh_{attempt_id[:12]}"),
            )
            if accepted:
                t = attempt_origin_acceptance.TABLES["merged"]
                db.execute(attempt_origin_acceptance.SCHEMA.format(table=t))
                db.execute(
                    "INSERT INTO attempt_origin_merges VALUES (?,?,?,?)",
                    (attempt_id, lead, "{}", stamp + 50),
                )
            if retired:
                db.execute(
                    retirement_record.ORIGIN_SCHEMA.format(table=retirement_record.ORIGIN_TABLE)
                )
                db.execute(
                    f"INSERT INTO {retirement_record.ORIGIN_TABLE}(attempt_id,receipt,session,requested_at) "  # noqa: S608
                    "VALUES (?,?,?,?)",
                    (attempt_id, "ee" * 16, sid, stamp + 20),
                )
        else:
            db.execute(
                "INSERT INTO attempt_launches VALUES (?,?,?,?)",
                (attempt_id, f"spore-{attempt_id}", harness, attempt_id),
            )
            db.execute(
                "INSERT INTO attempt_processes VALUES (?,?,?,?,?,?)",
                (attempt_id, Kind.PI.value, "owner", MEMBER, pid, stamp),
            )
            db.execute(
                "INSERT INTO attempt_readiness VALUES (?,?,?,?,1,1,NULL)",
                (attempt_id, stamp + 300, f"ch-{attempt_id}", sid),
            )
        for repo, number in pulls:
            db.execute("INSERT INTO attempt_pulls VALUES (?,?,?)", (attempt_id, repo, number))
    return sid


def write_pace(config_dir: Path, state_dir: Path, figures: dict[str, pace.Figure]) -> None:
    (config_dir / pace_config.CONFIG).write_text(PACE_TOML)
    settings = pace_config.load_settings(config_dir / pace_config.CONFIG)
    assert settings is not None
    entries = {
        name: pace.Entry(pace.source(settings.subscriptions[name]), (fig,), "ok")
        for name, fig in figures.items()
    }
    pace.save(state_dir, pace.State(entries, {}))


class SilentClock(World):
    def __init__(self, path: Path, patch: pytest.MonkeyPatch) -> None:
        super().__init__(path, patch)
        self.now = NOW
        self.state.mkdir(parents=True, exist_ok=True)
        self.switch = path / poll_idle.CONFIG
        self.switch.touch()
        self.sync = path / "config/slimemold/config.toml"
        self.sync.parent.mkdir(parents=True)
        self.sync.write_text(SYNC)
        self.transcripts = path / "transcripts"
        self.transcripts.mkdir()
        self.root = path
        self.bellhop_cfg = path / "bellhop.toml"
        self.configured_agents: list[str] = []
        self.recipients: list[str] = ["lead"]
        self.away: dict[str, dict[str, object]] = {}
        self.who_error: Exception | None = None
        self.field = Field()
        self.field.native = []
        self.field.table = {}
        self.bellhop_sends: list[tuple[str, ...]] = []
        self.bellhop_send_fn: Any = None
        patch.setattr(time, "time", lambda: self.now)
        patch.setattr(poll_silent, "probe", lambda env: self.field.call)
        patch.setattr(poll_silent, "processes", self.field.processes)
        patch.setattr(poll_idle, "probe", lambda env: self.field.call)
        patch.setattr(poll_idle, "processes", self.field.processes)
        patch.setattr(Services, "call", staticmethod(self._call))

    def _call(self, *args: str, timeout: float = 12) -> dict[str, Any]:
        if args[:1] == ("callboard",) and args[-1:] == ("who",):
            if self.who_error is not None:
                raise self.who_error
            return {
                "schema_version": 1,
                "status": "ok",
                "warnings": [],
                "participants": [
                    {"handle": h, "kind": "agent", "route": h, "away": self.away.get(h)}
                    for h in self.recipients
                ],
            }
        assert args[:2] == ("bellhop", "send")
        self.bellhop_sends.append(args)
        if callable(self.bellhop_send_fn):
            result: dict[str, Any] = self.bellhop_send_fn(args)
            return result
        sid = args[args.index("--urgency") + 2]
        key = args[args.index("--key") + 1]
        return ok(
            message={
                "id": f"bh_{len(self.bellhop_sends):012x}",
                "key": key,
                "state": "sent",
                "detail": None,
                "target": {"kind": "session", "session_id": sid},
            }
        )

    def add_worker(  # noqa: PLR0913
        self,
        *,
        attempt_id: str = ATTEMPT,
        task: str = "task",
        pid: int = 100,
        harness: str = "pi",
        origin: bool = False,
        subscription: str | None = "sub-a",
        pulls: tuple[tuple[str, int], ...] = (),
        phase: str = "working",
        obs_ago: int = 3600,
        mtime_ago: int | None = 3600,
        problem: str | None = None,
    ) -> tuple[str, Path | None]:
        sid = add_attempt(
            self.state,
            attempt_id=attempt_id,
            task=task,
            harness=harness,
            pid=pid,
            origin=origin,
            subscription=subscription,
            pulls=pulls,
        )
        self.field.table[pid] = Process(1, START, harness)
        tpath: Path | None = None
        if mtime_ago is not None:
            tpath = self.transcripts / f"{sid}.jsonl"
            tpath.write_text("")
            os.utime(tpath, (self.now - mtime_ago, self.now - mtime_ago))
        act: dict[str, object] = {"subagents": 0, **({"problem": problem} if problem else {})}
        self.field.native.append(
            {
                "agent": harness,
                "running": True,
                "remoteHost": None,
                "protocol": 1,
                "phase": phase,
                "observedAt": datetime.fromtimestamp(self.now - obs_ago, UTC).isoformat(),
                "activity": act,
                "process": {"pid": pid, "startedAt": START.isoformat()},
                "session": {"id": sid, "transcriptPath": str(tpath) if tpath else None},
            }
        )
        return sid, tpath

    def add_agent(  # noqa: PLR0913
        self,
        name: str,
        *,
        harness: str = "antigravity",
        pid: int = 300,
        phase: str = "working",
        obs_ago: int = 3600,
        mtime_ago: int | None = 3600,
        problem: str | None = None,
        configured: bool = True,
        recipient: bool = True,
        pi_provider: str | None = None,
        away: bool = False,
        away_ends_at: str | None = None,
        started: datetime = START,
    ) -> tuple[str, Path | None]:
        sid = str(UUID(poll_silent.agent_key(name)))
        if configured and name not in self.configured_agents:
            self.configured_agents.append(name)
        if recipient and name not in self.recipients:
            self.recipients.append(name)
        self.bellhop_cfg.write_text(
            "".join(f"[agents.{a}]\n" for a in self.configured_agents), encoding="utf-8"
        )
        self.sync.write_text(
            SYNC.replace('bellhop_config = "."', f'bellhop_config = "{self.bellhop_cfg}"').replace(
                'clock_recipients = ["lead"]',
                f"clock_recipients = {json.dumps(self.recipients)}",
            ),
            encoding="utf-8",
        )
        bpath = self.root / "xdg-state" / BINDINGS_FILE
        bpath.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(bpath)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
            db.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version', '3')")
            db.execute(
                "CREATE TABLE IF NOT EXISTS bindings ("
                "agent TEXT PRIMARY KEY, harness TEXT, session_id TEXT, state TEXT, "
                "tmux_target TEXT, pid INTEGER, app_server_pid INTEGER, process_started_at TEXT)"
            )
            db.execute(
                "INSERT OR REPLACE INTO bindings VALUES (?,?,?,'live',NULL,?,?,?)",
                (
                    name,
                    harness,
                    sid,
                    None if harness == "codex" else pid,
                    pid if harness == "codex" else None,
                    started.isoformat(),
                ),
            )
        bpath.chmod(0o600)
        if pi_provider is not None:
            hist = dict(provider_started.load(self.sync.parent))
            hist[name] = [(int(started.timestamp()) - 100, pi_provider)]
            provider_started.save(self.sync.parent, hist)
        if away:
            self.set_away(name, ends_at=away_ends_at)
        self.field.table[pid] = Process(1, started, harness)
        tpath: Path | None = None
        if mtime_ago is not None:
            tpath = self.transcripts / f"{sid}.jsonl"
            tpath.write_text("")
            os.utime(tpath, (self.now - mtime_ago, self.now - mtime_ago))
        act: dict[str, object] = {"subagents": 0, **({"problem": problem} if problem else {})}
        self.field.native.append(
            {
                "agent": harness,
                "running": True,
                "remoteHost": None,
                "protocol": 1,
                "phase": phase,
                "observedAt": datetime.fromtimestamp(self.now - obs_ago, UTC).isoformat(),
                "activity": act,
                "process": {"pid": pid, "startedAt": started.isoformat()},
                "session": {"id": sid, "transcriptPath": str(tpath) if tpath else None},
            }
        )
        return sid, tpath

    def set_away(self, handle: str, *, ends_at: str | None = None) -> None:
        self.away[handle] = {
            "handle": handle,
            "note": "away",
            "ends_at": ends_at,
            "started_at": START.isoformat(),
        }

    def clear_away(self, handle: str) -> None:
        self.away.pop(handle, None)

    def update(self, sid: str, *, phase: str | None = None, at: float | None = None) -> None:
        row = next(r for r in self.field.native if r["session"]["id"] == sid)
        if phase is not None:
            row["phase"] = phase
        if at is not None:
            row["observedAt"] = datetime.fromtimestamp(at, UTC).isoformat()
            if row["session"]["transcriptPath"]:
                os.utime(row["session"]["transcriptPath"], (at, at))

    def preview(self) -> None:
        assert cli.main(["poll", "--config", str(self.config), "--state-dir", str(self.state)]) == 0

    def service(self, patch: pytest.MonkeyPatch) -> None:
        paths = _cmd_common.ClockPaths(
            self.sync.parent.parent.parent, self.sync.parent.parent, self.state, {}
        )
        self.config.rename(self.sync.with_name("poll.toml"))
        self.switch.rename(self.sync.with_name(poll_idle.CONFIG))
        patch.setattr(_cmd_common, "clock_paths", lambda args: paths)
        patch.setattr(_cmd_common, "service_paths", lambda p: p)
        patch.setattr(
            service_policy,
            "installed_policy",
            lambda: service_policy.ClockPolicy(frozenset({"lead"})),
        )


@pytest.fixture
def sclock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SilentClock:
    return SilentClock(tmp_path, monkeypatch)


def test_woken_once_then_told_once_with_preview_and_claimed_pr(
    sclock: SilentClock, capsys: pytest.CaptureFixture[str]
) -> None:
    sid, _ = sclock.add_worker(
        pulls=(("o/r", 7),), obs_ago=3599, mtime_ago=3599, problem="rate_limit"
    )
    sclock.preview()
    assert capsys.readouterr().out == ""
    assert sclock.run() == 0 and sclock.bellhop_sends == []

    sclock.now += 1
    capsys.readouterr()
    sclock.preview()
    shown = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [e["kind"] for e in shown] == [poll_silent.WAKE_KIND]

    assert [sclock.run(), sclock.run()] == [0, 0]
    assert len(sclock.bellhop_sends) == 1
    args = sclock.bellhop_sends[0]
    assert "--session-only" in args and args[args.index("--urgency") + 1] == "idle"
    assert args[args.index("--key") + 1] == poll_silent.wake_key(ATTEMPT, NOW - 3599)
    text = args[args.index(sid) + 1]
    assert all(
        p in text for p in (poll_silent.iso_utc(NOW - 3599), "limit or an error", "keep waiting")
    )
    assert sclock.dms == []

    sclock.now += 15 * 60
    capsys.readouterr()
    sclock.preview()
    shown = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [e["kind"] for e in shown] == [poll_silent.KIND]
    assert [sclock.run(), sclock.run()] == [0, 0]
    assert len(sclock.bellhop_sends) == 1 and len(sclock.dms) == 1
    assert f"project/task (attempt {ATTEMPT})" in sclock.dms[0][1]
    assert "Slime Mold tried to wake it at " in sclock.dms[0][1]
    assert ", without effect." in sclock.dms[0][1]
    assert "Reported problem: rate_limit." in sclock.dms[0][1]


def test_worker_at_permission_prompt_is_reported_once_without_wake(
    sclock: SilentClock, capsys: pytest.CaptureFixture[str]
) -> None:
    sclock.add_worker(phase="permission", obs_ago=899, mtime_ago=0)
    sclock.field.native[0]["activity"]["subagents"] = 1
    assert sclock.run() == 0 and sclock.dms == []

    sclock.now += 1
    capsys.readouterr()
    sclock.preview()
    shown = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(e["kind"], e["to"]) for e in shown] == [(poll_silent.KIND, ["lead"])]

    assert [sclock.run(), sclock.run()] == [0, 0]
    [(to, text)] = sclock.dms
    assert to == "lead"
    assert text == (
        f"project/task (attempt {ATTEMPT}) has been waiting at a permission prompt since "
        f"{poll_silent.iso_utc(NOW - 899)}. Answer or decline it in the worker's terminal."
    )
    assert sclock.bellhop_sends == []


def test_answered_prompt_gives_no_message_and_next_prompt_counts_anew(sclock: SilentClock) -> None:
    sid, _ = sclock.add_worker(phase="permission", obs_ago=600, mtime_ago=600)
    assert sclock.run() == 0
    sclock.now += 300
    sclock.update(sid, phase="working", at=sclock.now)
    assert sclock.run() == 0 and sclock.dms == []

    sclock.update(sid, phase="permission")
    assert sclock.run() == 0 and sclock.dms == []
    sclock.now += 900
    assert sclock.run() == 0 and len(sclock.dms) == 1


def native_event(sclock: SilentClock, name: str) -> None:
    row = sclock.field.native[0]
    row["event"] = name
    row["observedAt"] = datetime.fromtimestamp(sclock.now, UTC).isoformat()


@pytest.mark.parametrize(
    ("event", "event_at", "expected"),
    [
        pytest.param("child:SubagentStop", 600, [900], id="sibling-before-notice"),
        pytest.param("child:SubagentStop", 1200, [900], id="sibling-after-notice"),
        pytest.param("child:PermissionRequest", 600, [1500], id="request-before-notice"),
        pytest.param("child:PermissionRequest", 900, [1800], id="request-when-due"),
        pytest.param("PermissionRequest", 1200, [900, 2100], id="request-after-notice"),
    ],
)
def test_only_a_new_request_restarts_the_prompt_interval(
    sclock: SilentClock, event: str, event_at: int, expected: list[int]
) -> None:
    sclock.add_worker(phase="permission", obs_ago=0, mtime_ago=0)
    native_event(sclock, "child:PermissionRequest")
    told_at = []
    for at in range(0, 3001, 300):
        sclock.now = NOW + at
        if at == event_at:
            native_event(sclock, event)
        before = len(sclock.dms)
        assert sclock.run() == 0
        told_at += [at] * (len(sclock.dms) - before)
    assert told_at == expected


@pytest.mark.parametrize(
    ("phase", "obs_ago"),
    [
        pytest.param("permission", 900, id="before-lead-notice"),
        pytest.param("working", 3600, id="before-wake"),
    ],
)
def test_prompt_first_seen_by_the_final_recheck_keeps_its_start(
    sclock: SilentClock, monkeypatch: pytest.MonkeyPatch, phase: str, obs_ago: int
) -> None:
    sid, _ = sclock.add_worker(phase=phase, obs_ago=obs_ago, mtime_ago=obs_ago)
    observe = poll_silent.observe
    calls: list[int] = []

    def ask_after_first(*args: Any) -> dict[str, poll_silent.Sample] | None:
        seen = observe(*args)
        if not calls:
            sclock.update(sid, phase="permission")
            native_event(sclock, "child:PermissionRequest")
        calls.append(1)
        return seen

    monkeypatch.setattr(poll_silent, "observe", ask_after_first)
    assert sclock.run() == 0 and len(calls) == 2
    assert sclock.dms == [] and sclock.bellhop_sends == []

    sclock.now = NOW + 300
    native_event(sclock, "child:SubagentStop")
    assert sclock.run() == 0
    sclock.now = NOW + 899
    assert sclock.run() == 0 and sclock.dms == []
    sclock.now = NOW + 900
    assert sclock.run() == 0 and len(sclock.dms) == 1


def test_prompt_seen_by_the_wake_recheck_survives_another_workers_notice(
    sclock: SilentClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid, _ = sclock.add_worker()
    sclock.add_worker(
        attempt_id=ATTEMPT_2,
        task="other",
        pid=102,
        subscription="sub-b",
        phase="permission",
        obs_ago=900,
        mtime_ago=900,
    )
    observe = poll_silent.observe
    calls: list[int] = []

    def ask_after_first(*args: Any) -> dict[str, poll_silent.Sample] | None:
        seen = observe(*args)
        if not calls:
            sclock.update(sid, phase="permission")
            native_event(sclock, "child:PermissionRequest")
        calls.append(1)
        return seen

    monkeypatch.setattr(poll_silent, "observe", ask_after_first)
    assert sclock.run() == 0
    assert [text.split()[0] for _, text in sclock.dms] == ["project/other"]

    sclock.now = NOW + 300
    native_event(sclock, "child:SubagentStop")
    assert sclock.run() == 0 and len(sclock.dms) == 1
    sclock.now = NOW + 900
    assert sclock.run() == 0
    assert [text.split()[0] for _, text in sclock.dms] == ["project/other", "project/task"]


def agent_file(transcript: Path | None, name: str, at: float) -> None:
    assert transcript is not None
    path = transcript.with_suffix("") / "subagents" / f"agent-{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")
    os.utime(path, (at, at))


def turn(sclock: SilentClock, sid: str, *, subagents: int) -> None:
    sclock.update(sid, phase="working", at=sclock.now)
    sclock.field.native[0]["event"] = "Stop" if subagents else "UserPromptSubmit"
    sclock.field.native[0]["activity"]["subagents"] = subagents


def test_subagent_prompt_hidden_by_later_main_turns_is_reported_once(
    sclock: SilentClock, capsys: pytest.CaptureFixture[str]
) -> None:
    sid, transcript = sclock.add_worker(phase="permission", obs_ago=0, mtime_ago=0)
    native_event(sclock, "child:PermissionRequest")
    sclock.field.native[0]["activity"]["subagents"] = 1
    agent_file(transcript, "finished", NOW - 7200)
    agent_file(transcript, "asking", NOW)
    told_at = []
    for at in range(0, 7201, 300):
        sclock.now = NOW + at
        if at:
            turn(sclock, sid, subagents=at // 300 % 2)
        if at == 3900:
            capsys.readouterr()
            sclock.preview()
            [shown] = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
            assert (shown["kind"], shown["to"]) == (poll_silent.KIND, ["lead"])
        before = len(sclock.dms)
        assert sclock.run() == 0
        told_at += [at] * (len(sclock.dms) - before)
    assert told_at == [3900]
    [(to, text)] = sclock.dms
    assert to == "lead"
    assert text == (
        f"project/task (attempt {ATTEMPT}) reports a running subagent, but none of its "
        f"subagents has written anything since {poll_silent.iso_utc(NOW)}. One may be waiting "
        "at a permission prompt or hang. Please look at the worker's terminal."
    )
    assert sclock.bellhop_sends == []


def test_subagent_that_writes_again_starts_a_new_period(sclock: SilentClock) -> None:
    sid, transcript = sclock.add_worker(obs_ago=0, mtime_ago=0)
    turn(sclock, sid, subagents=1)
    agent_file(transcript, "one", NOW - 3600)
    assert sclock.run() == 0 and len(sclock.dms) == 1

    agent_file(transcript, "one", NOW)
    assert sclock.run() == 0
    sclock.now += 3599
    assert sclock.run() == 0 and len(sclock.dms) == 1
    sclock.now += 1
    assert sclock.run() == 0 and len(sclock.dms) == 2


def test_main_session_silent_after_a_stalled_subagent_is_still_woken(sclock: SilentClock) -> None:
    sid, transcript = sclock.add_worker(obs_ago=0, mtime_ago=0)
    turn(sclock, sid, subagents=1)
    agent_file(transcript, "one", NOW - 3600)
    assert sclock.run() == 0 and len(sclock.dms) == 1

    turn(sclock, sid, subagents=0)
    assert sclock.run() == 0 and sclock.bellhop_sends == []
    sclock.now += 3600
    assert sclock.run() == 0 and len(sclock.bellhop_sends) == 1


def test_notice_waits_while_no_subagent_is_reported(sclock: SilentClock) -> None:
    sid, transcript = sclock.add_worker(obs_ago=0, mtime_ago=0)
    agent_file(transcript, "one", NOW - 3600)
    entry = poll_silent.Entry(NOW - 3600, NOW - 3600, agents=True)
    poll_silent.save(sclock.state / poll_silent.NAME, poll_silent.Ledger({ATTEMPT: entry}))
    turn(sclock, sid, subagents=0)
    assert sclock.run() == 0 and sclock.dms == []

    turn(sclock, sid, subagents=1)
    assert sclock.run() == 0 and len(sclock.dms) == 1


def test_permanent_agent_with_a_stalled_subagent_gives_no_notice(
    sclock: SilentClock, capsys: pytest.CaptureFixture[str]
) -> None:
    sid, transcript = sclock.add_agent("agent", obs_ago=0, mtime_ago=0)
    agent_file(transcript, "one", NOW - 3600)
    for subagents in (1, 0):
        turn(sclock, sid, subagents=subagents)
        assert sclock.run() == 0
    assert "worker-wake-no-effect" not in capsys.readouterr().out
    assert sclock.dms == [] and sclock.bellhop_sends == []


def test_stored_prompt_is_kept_apart_from_wakes(tmp_path: Path) -> None:
    path = tmp_path / poll_silent.NAME
    ledger = poll_silent.Ledger(
        {
            ATTEMPT: poll_silent.Entry(NOW - 3600, NOW),
            ATTEMPT_2: poll_silent.Entry(NOW - 900, NOW - 900, told=True, prompt=True),
            ATTEMPT_3: poll_silent.Entry(NOW - 3600, NOW - 3600, agents=True),
        }
    )
    poll_silent.save(path, ledger)
    assert poll_silent.load(path) == (ledger, None)
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["entries"] == {ATTEMPT: {"silent_since": NOW - 3600, "woke_at": NOW, "told": False}}


def test_not_woken_while_subscription_full_and_unreadable_pace_still_wakes(
    sclock: SilentClock,
) -> None:
    sclock.add_worker(
        attempt_id=ATTEMPT, task="t1", pid=101, subscription="sub-a", obs_ago=3600, mtime_ago=3600
    )
    sclock.add_worker(
        attempt_id=ATTEMPT_2, task="t2", pid=102, subscription="sub-b", obs_ago=3600, mtime_ago=3600
    )
    write_pace(
        sclock.config.parent,
        sclock.state,
        {
            "sub-a": pace.Figure(
                40.0, sclock.now + 86400, sclock.now - 60, full_until=sclock.now + 1800
            ),
            "sub-b": pace.Figure(100.0, sclock.now + 1800, sclock.now - 60, full_until=None),
        },
    )
    assert sclock.run() == 0 and sclock.bellhop_sends == []

    sclock.now += 1800
    (sclock.config.parent / pace_config.CONFIG).write_text("broken = [\n")
    assert sclock.run() == 0 and len(sclock.bellhop_sends) == 2


def test_one_wake_per_subscription_per_round(sclock: SilentClock) -> None:
    sid1, _ = sclock.add_worker(
        attempt_id=ATTEMPT, task="t1", pid=101, subscription="sub-a", obs_ago=4200, mtime_ago=4200
    )
    sid2, _ = sclock.add_worker(
        attempt_id=ATTEMPT_2,
        task="t2",
        pid=102,
        origin=True,
        harness="antigravity",
        subscription="sub-a",
        obs_ago=3900,
        mtime_ago=3900,
    )
    sid3, _ = sclock.add_worker(
        attempt_id=ATTEMPT_3, task="t3", pid=103, subscription="sub-b", obs_ago=3600, mtime_ago=3600
    )

    assert sclock.run() == 0
    assert [a[a.index("--urgency") + 2] for a in sclock.bellhop_sends] == [sid1, sid3]
    assert sclock.run() == 0
    assert [a[a.index("--urgency") + 2] for a in sclock.bellhop_sends[2:]] == [sid2]


def test_wake_echo_ignored_and_activity_in_between_ends_period(sclock: SilentClock) -> None:
    sid, _ = sclock.add_worker(obs_ago=3600, mtime_ago=3600)
    assert sclock.run() == 0
    woke_at = sclock.now

    # Bump within 2-minute echo window does not end the period.
    sclock.now = woke_at + 60
    sclock.update(sid, at=woke_at + 10)
    assert sclock.run() == 0 and sclock.dms == []

    # 15 minutes later -> lead notified once; still silent -> stays closed.
    sclock.now = woke_at + 15 * 60
    assert [sclock.run(), sclock.run()] == [0, 0]
    assert len(sclock.dms) == 1

    # Activity past wake+2m ends period; another 60m silence wakes again.
    active_at = sclock.now + 60
    sclock.now = active_at
    sclock.update(sid, at=active_at)
    assert sclock.run() == 0
    sclock.now = active_at + 3600
    assert sclock.run() == 0
    assert len(sclock.bellhop_sends) == 2


def test_wake_send_error_still_notifies_lead_after_15_minutes(sclock: SilentClock) -> None:
    sclock.add_worker(obs_ago=3600, mtime_ago=3600)

    def fail(args: tuple[str, ...]) -> dict[str, Any]:
        raise ServiceError("refused")

    sclock.bellhop_send_fn = fail
    assert sclock.run() == 0 and len(sclock.bellhop_sends) == 1 and sclock.dms == []
    sclock.now += 15 * 60
    assert sclock.run() == 0 and len(sclock.bellhop_sends) == 1 and len(sclock.dms) == 1


def test_transcript_mtime_and_unreadable_evidence(sclock: SilentClock) -> None:
    # Recent transcript mtime keeps worker active even if observedAt is old.
    sid, tpath = sclock.add_worker(obs_ago=4000, mtime_ago=60)
    assert tpath is not None
    assert sclock.run() == 0 and sclock.bellhop_sends == []

    # Future transcript mtime, symlink, and missing path all fail closed.
    os.utime(tpath, (sclock.now + 60, sclock.now + 60))
    assert sclock.run() == 0 and sclock.bellhop_sends == []
    tpath.unlink()
    assert sclock.run() == 0 and sclock.bellhop_sends == []
    real_file = sclock.transcripts / "real.jsonl"
    real_file.write_text("")
    tpath.symlink_to(real_file)
    assert sclock.run() == 0 and sclock.bellhop_sends == []
    tpath.unlink()

    # Corrupt state file is logged and cleared even when no worker is due.
    silent_file = sclock.state / poll_silent.NAME
    silent_file.write_text("broken")
    assert sclock.run() == 0 and not silent_file.exists()

    # Unreadable HooklineSinker report leaves an existing entry intact; subagents > 0 clears it.
    sid2, _ = sclock.add_worker(
        attempt_id=ATTEMPT_2, task="t2", pid=109, obs_ago=3600, mtime_ago=None
    )
    assert sclock.run() == 0 and len(sclock.bellhop_sends) == 1
    sclock.field.broken = OSError("probe failed")
    assert sclock.run() == 0 and poll_silent.load(silent_file)[0].entries.keys() == {ATTEMPT_2}
    sclock.field.broken = None
    next(r for r in sclock.field.native if r["session"]["id"] == sid2)["activity"]["subagents"] = 1
    assert sclock.run() == 0 and not silent_file.exists()
    assert sid != sid2


def test_installed_and_new_hooklinesinker_problem_rules(sclock: SilentClock) -> None:
    # Installed HLS: working without activity.problem wakes and notifies without Reported problem.
    sclock.add_worker(
        attempt_id=ATTEMPT,
        task="legacy",
        pid=201,
        origin=True,
        harness="antigravity",
        obs_ago=3600,
        mtime_ago=3600,
        problem=None,
    )
    assert sclock.run() == 0 and len(sclock.bellhop_sends) == 1
    sclock.now += 15 * 60
    assert (
        sclock.run() == 0 and len(sclock.dms) == 1 and "Reported problem:" not in sclock.dms[0][1]
    )

    # New HLS: idle with rate_limit or error wakes; idle with interrupted or None does not wake.
    sclock.add_worker(
        attempt_id=ATTEMPT_2,
        task="rl",
        pid=202,
        origin=True,
        harness="antigravity",
        pulls=(("o/r", 2),),
        phase="idle",
        obs_ago=3600,
        mtime_ago=3600,
        problem="rate_limit",
    )
    sclock.add_worker(
        attempt_id=ATTEMPT_3,
        task="err",
        pid=203,
        origin=True,
        harness="antigravity",
        subscription="sub-b",
        pulls=(("o/r", 3),),
        phase="idle",
        obs_ago=3600,
        mtime_ago=3600,
        problem="error",
    )
    sid_stop, _ = sclock.add_worker(
        attempt_id="44" * 16,
        task="stopped",
        pid=204,
        origin=True,
        harness="antigravity",
        subscription="sub-c",
        phase="idle",
        obs_ago=3600,
        mtime_ago=3600,
        problem="interrupted",
    )
    assert sclock.run() == 0
    woken = [a[a.index("--urgency") + 2] for a in sclock.bellhop_sends[1:]]
    assert woken == [SID_2, str(UUID(ATTEMPT_3))] and sid_stop not in woken
    assert any(
        "project/stopped" in body and "Reported problem: interrupted." in body
        for _, body in sclock.dms
    )


def test_origin_worker_idle_and_excluded_finished_or_retired(sclock: SilentClock) -> None:
    sclock.add_worker(
        attempt_id=ATTEMPT_2,
        task="idle-orig",
        pid=210,
        origin=True,
        harness="antigravity",
        phase="idle",
        obs_ago=900,
        mtime_ago=900,
    )
    add_attempt(
        sclock.state,
        attempt_id=ATTEMPT_3,
        task="done-orig",
        pid=211,
        origin=True,
        harness="antigravity",
        accepted=True,
    )
    assert sclock.run() == 0
    assert len(sclock.dms) == 1
    assert (
        f"project/idle-orig (attempt {ATTEMPT_2}) has been idle for 15 minutes." == sclock.dms[0][1]
    )


def test_silent_minutes_config_and_pause_restart_rules(
    sclock: SilentClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    sclock.switch.write_text("silent_minutes = 5\n")
    sclock.add_worker(obs_ago=300, mtime_ago=300)
    sclock.service(monkeypatch)
    decision = service_policy.StartDecision("allowed", "")
    monkeypatch.setattr(service_policy, "installed_start_decision", lambda: decision)
    assert cli.main(["poll", "--as-clock", "--apply"]) == 0 and len(sclock.bellhop_sends) == 1

    sclock.now += 15 * 60
    waits(sclock.sync.parent, "lead")
    jobs = [Job("lead", "restart", Cron.parse("* * * * *"))]
    monkeypatch.setattr(_cmd_common, "scheduled", lambda schedule: jobs)
    assert cli.main(["poll", "--as-clock", "--apply"]) == 0 and sclock.dms == []

    jobs.clear()
    record(sclock.sync.parent)
    assert cli.main(["poll", "--as-clock", "--apply"]) == 0 and len(sclock.dms) == 1

    # Removing worker-idle.toml drops an unsent wake/notice entry.
    sclock.add_worker(
        attempt_id=ATTEMPT_2, task="t2", pid=110, subscription="sub-b", obs_ago=300, mtime_ago=300
    )
    assert cli.main(["poll", "--as-clock", "--apply"]) == 0 and len(sclock.bellhop_sends) == 2
    sclock.sync.with_name(poll_idle.CONFIG).unlink()
    assert cli.main(["poll", "--as-clock", "--apply"]) == 0
    assert ATTEMPT_2 not in poll_silent.load(sclock.state / poll_silent.NAME)[0].entries


def _default_reply(args: tuple[str, ...]) -> dict[str, Any]:
    sid = args[args.index("--urgency") + 2]
    key = args[args.index("--key") + 1]
    return ok(
        message={
            "id": "bh_000000000001",
            "key": key,
            "state": "sent",
            "detail": None,
            "target": {"kind": "session", "session_id": sid},
        }
    )


def test_process_gone_with_reused_session_id_not_woken_or_idle(sclock: SilentClock) -> None:
    sid1, _ = sclock.add_worker(
        attempt_id=ATTEMPT, task="t1", pid=101, obs_ago=3600, mtime_ago=3600
    )
    sid2, _ = sclock.add_worker(
        attempt_id=ATTEMPT_2,
        task="t2",
        pid=102,
        origin=True,
        harness="antigravity",
        subscription="sub-b",
        obs_ago=3600,
        mtime_ago=3600,
    )
    later = datetime.fromtimestamp(START.timestamp() + 100, UTC)
    sclock.field.table = {201: Process(1, later, "pi"), 202: Process(1, later, "antigravity")}
    for row, new_pid in zip(sclock.field.native, (201, 202), strict=True):
        row["process"] = {"pid": new_pid, "startedAt": later.isoformat()}
    assert sclock.run() == 0 and sclock.bellhop_sends == []

    # Same reused session on an idle origin worker must not trigger worker-idle either.
    sclock.update(sid2, phase="idle")
    sclock.update(sid1, phase="idle")
    assert sclock.run() == 0 and sclock.dms == []

    # Even if original PID exists with a different start time, mismatch skips wake and idle.
    sclock.field.table = {102: Process(1, later, "antigravity")}
    sclock.field.native[1]["process"] = {"pid": 102, "startedAt": later.isoformat()}
    sclock.update(sid2, phase="working")
    assert sclock.run() == 0 and sclock.bellhop_sends == [] and sclock.dms == []


def test_recheck_before_wake_skips_retired_worker(sclock: SilentClock) -> None:
    sclock.add_worker(
        attempt_id=ATTEMPT, task="t1", pid=101, subscription="sub-a", obs_ago=4000, mtime_ago=4000
    )
    sid2, _ = sclock.add_worker(
        attempt_id=ATTEMPT_2,
        task="t2",
        pid=102,
        origin=True,
        harness="antigravity",
        subscription="sub-b",
        obs_ago=3600,
        mtime_ago=3600,
    )

    def retire_second(args: tuple[str, ...]) -> dict[str, Any]:
        with closing(_init_dispatch(sclock.state)) as db, db:
            db.execute(retirement_record.ORIGIN_SCHEMA.format(table=retirement_record.ORIGIN_TABLE))
            db.execute(
                f"INSERT OR IGNORE INTO {retirement_record.ORIGIN_TABLE}(attempt_id,receipt,session,requested_at) "  # noqa: S608
                "VALUES (?,?,?,?)",
                (ATTEMPT_2, "ee" * 16, sid2, int(sclock.now)),
            )
        return _default_reply(args)

    sclock.bellhop_send_fn = retire_second
    assert sclock.run() == 0
    assert len(sclock.bellhop_sends) == 1
    assert ATTEMPT_2 not in poll_silent.load(sclock.state / poll_silent.NAME)[0].entries


def test_recheck_before_wake_stops_when_rule_file_removed(sclock: SilentClock) -> None:
    sclock.add_worker(
        attempt_id=ATTEMPT, task="t1", pid=101, subscription="sub-a", obs_ago=4000, mtime_ago=4000
    )
    sclock.add_worker(
        attempt_id=ATTEMPT_2, task="t2", pid=102, subscription="sub-b", obs_ago=3600, mtime_ago=3600
    )

    def remove_rule(args: tuple[str, ...]) -> dict[str, Any]:
        sclock.switch.unlink(missing_ok=True)
        return _default_reply(args)

    sclock.bellhop_send_fn = remove_rule
    assert sclock.run() == 0
    assert len(sclock.bellhop_sends) == 1
    assert ATTEMPT_2 not in poll_silent.load(sclock.state / poll_silent.NAME)[0].entries


def test_recheck_before_wake_skips_worker_that_became_active(sclock: SilentClock) -> None:
    sclock.add_worker(
        attempt_id=ATTEMPT, task="t1", pid=101, subscription="sub-a", obs_ago=4000, mtime_ago=4000
    )
    sid2, _ = sclock.add_worker(
        attempt_id=ATTEMPT_2, task="t2", pid=102, subscription="sub-b", obs_ago=3600, mtime_ago=3600
    )

    def activate_second(args: tuple[str, ...]) -> dict[str, Any]:
        sclock.update(sid2, at=sclock.now)
        return _default_reply(args)

    sclock.bellhop_send_fn = activate_second
    assert sclock.run() == 0
    assert len(sclock.bellhop_sends) == 1
    assert ATTEMPT_2 not in poll_silent.load(sclock.state / poll_silent.NAME)[0].entries


def test_recheck_before_lead_dm_skips_worker_that_resumed_after_wake(sclock: SilentClock) -> None:
    sid2, _ = sclock.add_worker(
        attempt_id=ATTEMPT_2, task="t2", pid=102, subscription="sub-b", obs_ago=3600, mtime_ago=3600
    )
    assert sclock.run() == 0 and len(sclock.bellhop_sends) == 1
    woke_at = sclock.now

    # 15 minutes later: w1 is due for a wake while w2 is due for its lead DM.
    # While Bellhop is busy waking w1, w2 resumes at woke_at + 905s.
    sclock.now = woke_at + 900
    sclock.add_worker(
        attempt_id=ATTEMPT, task="t1", pid=101, subscription="sub-a", obs_ago=3600, mtime_ago=3600
    )

    def resume_second_during_wake(args: tuple[str, ...]) -> dict[str, Any]:
        sclock.now = woke_at + 905
        sclock.update(sid2, at=woke_at + 905)
        return _default_reply(args)

    sclock.bellhop_send_fn = resume_second_during_wake
    assert sclock.run() == 0
    assert sclock.dms == []
    assert ATTEMPT_2 not in poll_silent.load(sclock.state / poll_silent.NAME)[0].entries


def _retire_origin(state: Path, attempt_id: str, sid: str, now: float) -> None:
    with closing(_init_dispatch(state)) as db, db:
        db.execute(retirement_record.ORIGIN_SCHEMA.format(table=retirement_record.ORIGIN_TABLE))
        db.execute(
            f"INSERT OR IGNORE INTO {retirement_record.ORIGIN_TABLE}"  # noqa: S608
            "(attempt_id,receipt,session,requested_at) VALUES (?,?,?,?)",
            (attempt_id, "ee" * 16, sid, int(now)),
        )


@pytest.mark.parametrize("change", ["retired", "rule-removed"])
def test_change_during_last_probe_before_wake_sends_nothing(
    sclock: SilentClock, change: str
) -> None:
    sid, _ = sclock.add_worker(
        attempt_id=ATTEMPT,
        task="t1",
        pid=101,
        origin=True,
        harness="antigravity",
        pulls=(("o/r", 1),),
        obs_ago=3600,
        mtime_ago=3600,
    )
    fired = False

    def during_last_probe() -> None:
        nonlocal fired
        if len(sclock.field.probes) == 2 and not fired:
            fired = True
            if change == "retired":
                _retire_origin(sclock.state, ATTEMPT, sid, sclock.now)
            else:
                sclock.switch.unlink()

    sclock.field.on_probe = during_last_probe
    assert sclock.run() == 0
    assert fired
    assert sclock.bellhop_sends == []
    assert ATTEMPT not in poll_silent.load(sclock.state / poll_silent.NAME)[0].entries


@pytest.mark.parametrize("change", ["retired", "rule-removed"])
def test_change_during_last_probe_before_lead_dm_sends_nothing(
    sclock: SilentClock, change: str
) -> None:
    sid, _ = sclock.add_worker(
        attempt_id=ATTEMPT,
        task="t1",
        pid=101,
        origin=True,
        harness="antigravity",
        pulls=(("o/r", 1),),
        obs_ago=3600,
        mtime_ago=3600,
    )
    assert sclock.run() == 0 and len(sclock.bellhop_sends) == 1

    sclock.now += 15 * 60
    sclock.field.probes.clear()
    fired = False

    def during_last_probe() -> None:
        nonlocal fired
        if len(sclock.field.probes) == 2 and not fired:
            fired = True
            if change == "retired":
                _retire_origin(sclock.state, ATTEMPT, sid, sclock.now)
            else:
                sclock.switch.unlink()

    sclock.field.on_probe = during_last_probe
    assert sclock.run() == 0
    assert fired
    assert sclock.dms == []


def test_permanent_agent_woken_once_for_limit_and_error_with_no_lead_dm(
    sclock: SilentClock, capsys: pytest.CaptureFixture[str]
) -> None:
    sid1, _ = sclock.add_agent(
        "agent-a", harness="antigravity", pid=301, phase="working", obs_ago=3900, mtime_ago=3900
    )
    sid2, _ = sclock.add_agent(
        "agent-b",
        harness="claude",
        pid=302,
        phase="idle",
        obs_ago=3600,
        mtime_ago=3600,
        problem="error",
    )
    capsys.readouterr()
    sclock.preview()
    shown = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert {e.get("agent") for e in shown} == {"agent-a", "agent-b"}

    assert [sclock.run(), sclock.run()] == [0, 0]
    assert len(sclock.bellhop_sends) == 2
    by_sid = {
        a[a.index("--urgency") + 2]: a[a.index("--urgency") + 3] for a in sclock.bellhop_sends
    }
    assert by_sid[sid1] == (
        "The clock has seen no activity from you for 65 minutes. "
        "If you stopped at a limit or an error, carry on with what you had in hand. "
        "If a command of yours is still running, keep waiting for it. "
        "If nothing is in hand, end your turn."
    )
    assert by_sid[sid2] == (
        "The clock has seen no activity from you for 60 minutes. "
        "If you stopped at a limit or an error, carry on with what you had in hand. "
        "If a command of yours is still running, keep waiting for it. "
        "If nothing is in hand, end your turn."
    )
    # Ledger stays compatible with c340df1f's strict 32-hex attempt-key loader.
    raw = json.loads((sclock.state / poll_silent.NAME).read_text(encoding="utf-8"))
    assert raw["version"] == 1 and raw["pending"] == []
    assert set(raw["entries"]) == {
        poll_silent.agent_key("agent-a"),
        poll_silent.agent_key("agent-b"),
    }
    assert all(set(v) == {"silent_since", "woke_at", "told"} for v in raw["entries"].values())

    # 15m later: no lead DM, logged once as worker-wake-no-effect.
    sclock.now += 15 * 60
    capsys.readouterr()
    assert [sclock.run(), sclock.run()] == [0, 0]
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    no_eff = [e for e in events if e.get("status") == "worker-wake-no-effect"]
    assert {e["agent"] for e in no_eff} == {"agent-a", "agent-b"}
    assert len(no_eff) == 2 and sclock.dms == []


@pytest.mark.parametrize("harness", ["claude", "codex", "pi", "antigravity"])
def test_permanent_agent_plain_idle_never_woken_on_any_harness(
    sclock: SilentClock, harness: str, capsys: pytest.CaptureFixture[str]
) -> None:
    sclock.add_agent(
        f"agent-{harness}",
        harness=harness,
        pid=310,
        phase="idle",
        obs_ago=7200,
        mtime_ago=7200,
        problem=None,
    )
    sclock.add_agent(
        f"stop-{harness}",
        harness=harness,
        pid=311,
        phase="idle",
        obs_ago=7200,
        mtime_ago=7200,
        problem="interrupted",
    )
    capsys.readouterr()
    sclock.preview()
    assert capsys.readouterr().out == ""
    assert sclock.run() == 0
    assert sclock.bellhop_sends == [] and sclock.dms == []
    assert not (sclock.state / poll_silent.NAME).exists()


def test_permanent_agent_process_mismatch_and_unconfigured_ignored(sclock: SilentClock) -> None:
    sclock.add_agent("agent-a", harness="antigravity", pid=320, obs_ago=3600, mtime_ago=3600)
    sclock.add_agent(
        "side-like", harness="pi", pid=321, obs_ago=3600, mtime_ago=3600, configured=False
    )
    later = datetime.fromtimestamp(START.timestamp() + 100, UTC)
    sclock.field.table[320] = Process(1, later, "antigravity")
    sclock.field.native[0]["process"] = {"pid": 320, "startedAt": later.isoformat()}
    assert sclock.run() == 0 and sclock.bellhop_sends == []


def test_permanent_agent_away_skipped_until_back(sclock: SilentClock) -> None:
    sclock.add_agent(
        "agent-away",
        harness="antigravity",
        pid=330,
        obs_ago=4200,
        mtime_ago=4200,
        away=True,
    )
    sid_other, _ = sclock.add_agent(
        "agent-free", harness="antigravity", pid=331, obs_ago=3600, mtime_ago=3600
    )
    assert sclock.run() == 0
    assert [a[a.index("--urgency") + 2] for a in sclock.bellhop_sends] == [sid_other]

    # Unreadable Callboard who blocks permanent agents while dispatched workers still wake.
    sclock.clear_away("agent-away")
    sid_worker, _ = sclock.add_worker(
        attempt_id=ATTEMPT, task="t1", pid=101, subscription="sub-a", obs_ago=3600, mtime_ago=3600
    )
    sclock.who_error = ServiceError("callboard down")
    assert sclock.run() == 0
    assert [a[a.index("--urgency") + 2] for a in sclock.bellhop_sends[1:]] == [sid_worker]

    # Once Callboard responds and agent is back, it wakes.
    sclock.who_error = None
    assert sclock.run() == 0 and len(sclock.bellhop_sends) == 3


@pytest.mark.parametrize("fault", ["corrupt-bindings", "missing-bindings", "missing-config"])
def test_agent_store_fault_keeps_workers_running_and_preserves_agent_ledger(
    sclock: SilentClock, capsys: pytest.CaptureFixture[str], fault: str
) -> None:
    sclock.add_agent("agent-a", harness="antigravity", pid=335, obs_ago=3600, mtime_ago=3600)
    assert sclock.run() == 0 and len(sclock.bellhop_sends) == 1
    agent_key = poll_silent.agent_key("agent-a")
    woke_at = poll_silent.load(sclock.state / poll_silent.NAME)[0].entries[agent_key].woke_at

    # Faulty or missing agent config/bindings: workers still run; agent entry stays intact.
    bpath = sclock.root / "xdg-state" / BINDINGS_FILE
    target = sclock.bellhop_cfg if fault == "missing-config" else bpath
    good_bytes = target.read_bytes()
    if fault == "corrupt-bindings":
        target.write_text("corrupt", encoding="utf-8")
    else:
        target.unlink()
    sid_worker, _ = sclock.add_worker(
        attempt_id=ATTEMPT, task="t1", pid=101, subscription="sub-a", obs_ago=3600, mtime_ago=3600
    )
    capsys.readouterr()
    sclock.preview()
    shown = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [e["attempt"] for e in shown] == [ATTEMPT]

    assert sclock.run() == 0
    assert [a[a.index("--urgency") + 2] for a in sclock.bellhop_sends[1:]] == [sid_worker]
    entries = poll_silent.load(sclock.state / poll_silent.NAME)[0].entries
    assert agent_key in entries and entries[agent_key].woke_at == woke_at

    # After recovery: agent-a is NOT woken a second time, and 15m no-effect timer still fires.
    target.write_bytes(good_bytes)
    if fault == "missing-bindings":
        target.chmod(0o600)
    assert sclock.run() == 0 and len(sclock.bellhop_sends) == 2
    sclock.now = woke_at + 15 * 60
    capsys.readouterr()
    assert sclock.run() == 0
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert any(
        e.get("status") == "worker-wake-no-effect" and e.get("agent") == "agent-a" for e in events
    )


def test_permanent_agent_restart_slot_skipped(
    sclock: SilentClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    sclock.add_agent("agent-r", harness="antigravity", pid=340, obs_ago=3600, mtime_ago=3600)
    jobs = [Job("agent-r", "restart", Cron.parse("* * * * *"))]
    monkeypatch.setattr(_cmd_common, "scheduled", lambda schedule: jobs)
    assert sclock.run() == 0 and sclock.bellhop_sends == []

    jobs.clear()
    minute = int(sclock.now // 60)
    Journal(sclock.state).save(
        restart_record.slot_at("agent-r", minute), Intent("restart", "old", True, "cb_0123456789ab")
    )
    restart_record.save(
        sclock.state, restart_record.Round("a" * 32, int(sclock.now), False, {"agent-r": (minute,)})
    )
    assert sclock.run() == 0 and sclock.bellhop_sends == []

    (sclock.state / restart_record.NAME).unlink()
    assert sclock.run() == 0 and len(sclock.bellhop_sends) == 1


def test_permanent_agent_full_subscription_including_pi(sclock: SilentClock) -> None:
    sclock.add_agent(
        "agent-pi",
        harness="pi",
        pid=350,
        phase="idle",
        obs_ago=3600,
        mtime_ago=3600,
        problem="rate_limit",
        pi_provider="openai",
    )
    pace_toml = PACE_TOML + (
        '\n[subscriptions.openai]\nprovider = "openai"\naccount = "acct-o"\n'
        'weekly = "week"\nshort = "short"\n'
    )
    (sclock.config.parent / pace_config.CONFIG).write_text(pace_toml, encoding="utf-8")
    settings = pace_config.load_settings(sclock.config.parent / pace_config.CONFIG)
    assert settings is not None
    fig = pace.Figure(40.0, sclock.now + 86400, sclock.now - 60, full_until=sclock.now + 1800)
    entry = pace.Entry(pace.source(settings.subscriptions["openai"]), (fig,), "ok")
    pace.save(sclock.state, pace.State({"openai": entry}, {}))

    assert sclock.run() == 0 and sclock.bellhop_sends == []
    sclock.now += 1800
    assert sclock.run() == 0 and len(sclock.bellhop_sends) == 1


@pytest.mark.parametrize("change", ["binding", "rule-removed", "away", "unconfigured"])
def test_permanent_agent_changed_during_last_probe_sends_nothing(
    sclock: SilentClock, change: str
) -> None:
    sclock.add_agent("agent-c", harness="antigravity", pid=360, obs_ago=3600, mtime_ago=3600)
    fired = False

    def during_last_probe() -> None:
        nonlocal fired
        if len(sclock.field.probes) == 2 and not fired:
            fired = True
            if change == "binding":
                bpath = sclock.root / "xdg-state" / BINDINGS_FILE
                with closing(sqlite3.connect(bpath)) as db, db:
                    db.execute("UPDATE bindings SET state='failed' WHERE agent='agent-c'")
            elif change == "rule-removed":
                sclock.switch.unlink()
            elif change == "away":
                sclock.set_away("agent-c")
            else:
                sclock.bellhop_cfg.write_text("", encoding="utf-8")

    sclock.field.on_probe = during_last_probe
    assert sclock.run() == 0
    assert fired and sclock.bellhop_sends == []
    assert (
        poll_silent.agent_key("agent-c")
        not in poll_silent.load(sclock.state / poll_silent.NAME)[0].entries
    )


def test_permanent_agent_provider_hold_skipped(sclock: SilentClock) -> None:
    sclock.add_agent("agent-a", harness="antigravity", pid=365, obs_ago=3600, mtime_ago=3600)
    waits(sclock.sync.parent, "agent-a", until=sclock.now + 1000)
    assert sclock.run() == 0 and sclock.bellhop_sends == []

    record(sclock.sync.parent)
    assert sclock.run() == 0 and len(sclock.bellhop_sends) == 1


def test_subscription_slot_falls_through_when_older_candidate_drops_out(
    sclock: SilentClock,
) -> None:
    # Two workers on sub-a and two agents on google: the older of each drops out at its recheck.
    sid_old_w, _ = sclock.add_worker(
        attempt_id=ATTEMPT_2,
        task="t-old",
        pid=102,
        subscription="sub-a",
        pulls=(("o/r", 2),),
        obs_ago=4200,
        mtime_ago=4200,
    )
    sid_new_w, _ = sclock.add_worker(
        attempt_id=ATTEMPT,
        task="t-new",
        pid=101,
        subscription="sub-a",
        pulls=(("o/r", 1),),
        obs_ago=3600,
        mtime_ago=3600,
    )
    sid_old_a, _ = sclock.add_agent(
        "agent-old", harness="antigravity", pid=375, obs_ago=4200, mtime_ago=4200
    )
    sid_new_a, _ = sclock.add_agent(
        "agent-new", harness="antigravity", pid=376, obs_ago=3600, mtime_ago=3600
    )

    def drop_older_during_recheck() -> None:
        if len(sclock.field.probes) == 2:
            next(r for r in sclock.field.native if r["session"]["id"] == sid_old_w)["activity"] = {}
        elif len(sclock.field.probes) == 4:
            next(r for r in sclock.field.native if r["session"]["id"] == sid_old_a)["activity"] = {}

    sclock.field.on_probe = drop_older_during_recheck
    assert sclock.run() == 0
    assert [a[a.index("--urgency") + 2] for a in sclock.bellhop_sends] == [sid_new_w, sid_new_a]
    entries = poll_silent.load(sclock.state / poll_silent.NAME)[0].entries
    assert set(entries) == {ATTEMPT, poll_silent.agent_key("agent-new")}


def test_permanent_agent_probe_failure_does_not_block_worker_behind_it(sclock: SilentClock) -> None:
    # Agent is older than worker, so wakes_due orders it first.
    sclock.add_agent("agent-first", harness="antigravity", pid=370, obs_ago=4200, mtime_ago=4200)
    sid_worker, _ = sclock.add_worker(
        attempt_id=ATTEMPT,
        task="t1",
        pid=101,
        subscription="sub-a",
        pulls=(("o/r", 1),),
        obs_ago=3600,
        mtime_ago=3600,
    )
    fired = False

    def break_binding_during_agent_probe() -> None:
        nonlocal fired
        if len(sclock.field.probes) == 2 and not fired:
            fired = True
            bpath = sclock.root / "xdg-state" / BINDINGS_FILE
            with closing(sqlite3.connect(bpath)) as db, db:
                db.execute("UPDATE bindings SET state='failed' WHERE agent='agent-first'")

    sclock.field.on_probe = break_binding_during_agent_probe
    assert sclock.run() == 0
    assert fired
    assert [a[a.index("--urgency") + 2] for a in sclock.bellhop_sends] == [sid_worker]
    entries = poll_silent.load(sclock.state / poll_silent.NAME)[0].entries
    assert ATTEMPT in entries and poll_silent.agent_key("agent-first") not in entries


def test_callboard_who_timeout_across_many_agents_does_not_starve_worker(
    sclock: SilentClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(18):
        sclock.add_agent(
            f"agent-{i:02d}",
            harness="antigravity",
            pid=400 + i,
            obs_ago=4200 + i,
            mtime_ago=4200 + i,
        )
    sid_worker, _ = sclock.add_worker(
        attempt_id=ATTEMPT,
        task="t1",
        pid=101,
        subscription="sub-a",
        pulls=(("o/r", 1),),
        obs_ago=3600,
        mtime_ago=3600,
    )
    mono = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: mono[0])
    who_calls = 0
    orig_call = sclock._call

    def slow_who(*args: str, timeout: float = 12) -> dict[str, Any]:
        nonlocal who_calls
        if args[:1] == ("callboard",) and args[-1:] == ("who",):
            who_calls += 1
            mono[0] += timeout
            raise ServiceError("timed out")
        return orig_call(*args, timeout=timeout)

    monkeypatch.setattr(Services, "call", staticmethod(slow_who))
    assert sclock.run() == 0
    assert [a[a.index("--urgency") + 2] for a in sclock.bellhop_sends] == [sid_worker]
    assert who_calls == 1
    assert set(poll_silent.load(sclock.state / poll_silent.NAME)[0].entries) == {ATTEMPT}


def test_agent_binding_failure_does_not_block_worker_wake_or_lead_dm(sclock: SilentClock) -> None:
    sclock.add_worker(
        attempt_id=ATTEMPT_2,
        task="t2",
        pid=102,
        subscription="sub-b",
        pulls=(("o/r", 2),),
        obs_ago=3600,
        mtime_ago=3600,
    )
    assert sclock.run() == 0 and len(sclock.bellhop_sends) == 1

    sclock.now += 15 * 60
    sclock.add_agent("agent-bad", harness="antigravity", pid=380, obs_ago=4200, mtime_ago=4200)
    sid_w1, _ = sclock.add_worker(
        attempt_id=ATTEMPT,
        task="t1",
        pid=101,
        subscription="sub-a",
        pulls=(("o/r", 1),),
        obs_ago=3600,
        mtime_ago=3600,
    )

    def break_agent_binding() -> None:
        bpath = sclock.root / "xdg-state" / BINDINGS_FILE
        if bpath.exists():
            with closing(sqlite3.connect(bpath)) as db, db:
                db.execute("UPDATE bindings SET state='failed' WHERE agent='agent-bad'")

    sclock.field.on_probe = break_agent_binding
    assert sclock.run() == 0
    assert [a[a.index("--urgency") + 2] for a in sclock.bellhop_sends[1:]] == [sid_w1]
    assert len(sclock.dms) == 1 and f"project/t2 (attempt {ATTEMPT_2})" in sclock.dms[0][1]
    assert (
        poll_silent.agent_key("agent-bad")
        not in poll_silent.load(sclock.state / poll_silent.NAME)[0].entries
    )


def test_preview_matches_apply_order_workers_before_agents_on_same_subscription(
    sclock: SilentClock, capsys: pytest.CaptureFixture[str]
) -> None:
    sclock.add_agent("agent-old", harness="antigravity", pid=385, obs_ago=4300, mtime_ago=4300)
    sid_worker, _ = sclock.add_worker(
        attempt_id=ATTEMPT,
        task="t1",
        pid=101,
        subscription="google",
        pulls=(("o/r", 1),),
        obs_ago=3900,
        mtime_ago=3900,
    )
    capsys.readouterr()
    sclock.preview()
    shown = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [e["session"] for e in shown] == [sid_worker]

    assert sclock.run() == 0
    assert [a[a.index("--urgency") + 2] for a in sclock.bellhop_sends] == [sid_worker]
