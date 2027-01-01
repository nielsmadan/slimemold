import json
import os
import shutil
import socket
import stat
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from slimemold.runtime import start_record
from slimemold.runtime.leftover_sessions import Generation
from slimemold.runtime.self_exit import Process
from slimemold.runtime.start_record import StartHarness, StartRecord, format_utc, parse_utc
from slimemold.scheduler.clock_io import Snapshot
from slimemold.scheduler.journal import Intent
from slimemold.scheduler.schedule import Cron, Job, Slot
from slimemold.scheduler.tick import classify
from slimemold.sessions import permanent_start as ps
from slimemold.sessions.permanent_start import (
    BellhopReply,
    Deps,
    OwnedHandle,
    PolicyDecision,
    PolicyHold,
    PolicyInput,
    StartTarget,
    StopResult,
    TransientOpenError,
    WakeRequest,
    bootstrap_text,
    build_spawn_env,
    capped_retry,
    default_sandbox_check,
    effective_deadline,
    finish_attempt,
    fulfill_requested,
    parse_wake_request,
    safe_message,
    settle_agent,
    start_permanent,
)


def _proc(pid: int, started_at: int, parent: int = 1) -> Process:
    return Process(
        parent=parent, start=datetime.fromtimestamp(started_at, UTC), executable="/bin/sh"
    )


@dataclass
class FakeBellhop:
    view_result: Snapshot | str = field(default_factory=lambda: Snapshot(None, frozenset()))
    announce_reply: BellhopReply | None = None
    status_reply: BellhopReply | None = None
    complete_reply: BellhopReply = field(
        default_factory=lambda: BellhopReply(True, {"status": "ok"})
    )
    fail_reply: BellhopReply = field(default_factory=lambda: BellhopReply(True, {"status": "ok"}))
    calls: list[tuple[object, ...]] = field(default_factory=list)
    timeouts: list[float] = field(default_factory=list)

    def view(self, agent: str, timeout: float) -> Snapshot | str:
        self.calls.append(("view", agent))
        self.timeouts.append(timeout)
        return self.view_result

    def announce(
        self,
        agent: str,
        attempt_id: str,
        deadline: int,
        session_id: str | None,
        timeout: float,
    ) -> BellhopReply:
        self.calls.append(("announce", agent, attempt_id, deadline, session_id))
        self.timeouts.append(timeout)
        if self.announce_reply is not None:
            return self.announce_reply
        return BellhopReply(
            True,
            {
                "status": "ok",
                "replayed": False,
                "attempt": {
                    "attempt_id": attempt_id,
                    "state": "starting",
                    "session_id": session_id,
                    "marker": f"mk-{attempt_id[:8]}" if session_id is None else None,
                    "deadline": format_utc(deadline),
                },
            },
        )

    def status(self, agent: str, attempt_id: str, timeout: float) -> BellhopReply:
        self.calls.append(("status", agent, attempt_id))
        self.timeouts.append(timeout)
        if self.status_reply is not None:
            return self.status_reply
        return BellhopReply(False, {}, "attempt_unknown", "unknown")

    def complete(
        self, agent: str, attempt_id: str, session_id: str, timeout: float
    ) -> BellhopReply:
        self.calls.append(("complete", agent, attempt_id, session_id))
        self.timeouts.append(timeout)
        return self.complete_reply

    def fail(self, agent: str, attempt_id: str, reason: str, timeout: float) -> BellhopReply:
        self.calls.append(("fail", agent, attempt_id, reason))
        self.timeouts.append(timeout)
        return self.fail_reply


class Clock:
    def __init__(self, now: float = 1_700_000_000.0) -> None:
        self.now = now
        self.mono = 100.0

    def wall(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self.mono

    def sleep(self, seconds: float) -> None:
        step = max(seconds, 0.5)
        self.now += step
        self.mono += step


_TEMP_RUN_DIRS: list[Path] = []


@pytest.fixture(autouse=True)
def _cleanup_temp_run_dirs() -> Iterator[None]:
    yield
    while _TEMP_RUN_DIRS:
        shutil.rmtree(_TEMP_RUN_DIRS.pop(), ignore_errors=True)


def _target(
    tmp_path: Path, harness: StartHarness = "claude", runtime_dir: Path | None = None
) -> StartTarget:
    if runtime_dir is None:
        runtime = Path(tempfile.mkdtemp(dir="/tmp", prefix="sm-"))
        _TEMP_RUN_DIRS.append(runtime)
    else:
        runtime = runtime_dir
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    state = tmp_path / "state"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    cwd = tmp_path / "work"
    cwd.mkdir(parents=True, exist_ok=True)
    prompt = tmp_path / "demo.md"
    prompt.write_text("# demo\n", encoding="utf-8")
    return StartTarget(
        agent="demo",
        harness=harness,
        model="model-x",
        effort="low",
        cwd=cwd,
        prompt_path=prompt,
        launch_prefix=(
            "/opt/bin/slimemold",
            "launch",
            "--config",
            str(tmp_path / "l.toml"),
            harness,
        ),
        runtime_dir=runtime,
        state_dir=state,
        env={"PATH": "/opt/bin:/usr/bin:/bin", "XDG_STATE_HOME": str(state)},
        tick_interval_secs=300,
        export_claude_relay=lambda _role, _env, _to: tmp_path / "bellhop-mcp.json",
    )


@pytest.fixture
def short_run() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="smr-") as name:
        yield Path(name)


def _deps(  # noqa: PLR0913
    bellhop: FakeBellhop,
    clock: Clock,
    *,
    policy: PolicyDecision = None,
    sandboxed: bool = False,
    table: Mapping[int, Process] | None = None,
    hls: Mapping[str, object] | None = None,
    attempt_id: str = "att-1",
    session_id: str = "sess-1",
    opened_argv: list[tuple[str, ...]] | None = None,
    finisher_gen: Generation | None = None,
    stop_result: StopResult = "gone",
    stops: list[StartRecord] | None = None,
) -> Deps:
    finisher = Generation(300, 1_700_000_000) if finisher_gen is None else finisher_gen
    procs = (
        dict(table)
        if table is not None
        else {
            1: _proc(1, 1_700_000_000, parent=0),
            100: _proc(100, 1_700_000_000),
            200: _proc(200, 1_700_000_000),
            210: _proc(210, 1_700_000_000),
            211: _proc(211, 1_700_000_000, parent=210),
            300: _proc(300, 1_700_000_000),
        }
    )

    def open_terminal(
        _target: StartTarget,
        _rec: StartRecord,
        argv: tuple[str, ...],
        sock: Path,
        _timeout: float,
        on_server: Callable[[Generation], None],
    ) -> OwnedHandle:
        if opened_argv is not None:
            opened_argv.append(argv)
        on_server(Generation(200, 1_700_000_000))
        return OwnedHandle(
            server_pid=200, server_started_at=1_700_000_000, pane_pid=210, socket=sock
        )

    def stop_terminal(_target: StartTarget, rec: StartRecord, _timeout: float) -> StopResult:
        if stops is not None:
            stops.append(rec)
        return stop_result

    return Deps(
        bellhop=bellhop,
        hls_sessions=lambda _t: hls if hls is not None else {"sessions": []},
        processes=lambda _t: procs,
        policy=lambda _inp: policy,
        sandbox_check=lambda _t, _to: sandboxed,
        open_terminal=open_terminal,
        spawn_finisher=lambda _t, _r, _h, _to: finisher,
        stop_terminal=stop_terminal,
        clock=clock.monotonic,
        wall=clock.wall,
        sleep=clock.sleep,
        new_attempt_id=lambda: attempt_id,
        new_session_id=lambda: session_id,
        self_pid=lambda: 100,
    )


def test_parse_wake_request_and_exact_v1_replies() -> None:
    req = parse_wake_request(
        json.dumps(
            {
                "schema_version": 1,
                "agent": "demo",
                "request_id": "wk_abc",
                "deadline": "2026-12-31T18:00:30Z",
            }
        ),
        "demo",
    )
    assert (req.agent, req.request_id) == ("demo", "wk_abc")
    for bad in (
        "nope",
        json.dumps(
            {
                "schema_version": 2,
                "agent": "demo",
                "request_id": "wk",
                "deadline": "2026-12-31T18:00:30Z",
            }
        ),
        json.dumps(
            {
                "schema_version": 1,
                "agent": "other",
                "request_id": "wk",
                "deadline": "2026-12-31T18:00:30Z",
            }
        ),
        json.dumps(
            {
                "schema_version": 1,
                "agent": "demo",
                "request_id": "bad\n",
                "deadline": "2026-12-31T18:00:30Z",
            }
        ),
        json.dumps(
            {
                "schema_version": 1,
                "agent": "demo",
                "request_id": "w" * 300,
                "deadline": "2026-12-31T18:00:30Z",
            }
        ),
    ):
        with pytest.raises(ValueError):
            parse_wake_request(bad, "demo")

    started = ps.StartReply("started", attempt_id="a1", deadline=1_700_000_120)
    assert set(started.to_json(request_id="wk", wake=True)) == {
        "schema_version",
        "request_id",
        "outcome",
        "attempt_id",
        "deadline",
    }
    deferred = ps.StartReply("deferred", retry_at=1_700_000_060, reason="paused", message="paused")
    assert set(deferred.to_json(request_id="wk", wake=True)) == {
        "schema_version",
        "request_id",
        "outcome",
        "retry_at",
    }
    assert deferred.to_json(wake=False)["reason"] == "paused"
    assert deferred.exit_code(wake=True) == 0
    assert deferred.exit_code(wake=False) == 75
    assert ps.StartReply("failed", reason="x", message="y").exit_code(wake=False) == 1


def test_environment_isolation_and_bootstrap_texts() -> None:
    env = build_spawn_env(
        {
            "HOME": "/account",
            "PATH": "/opt/bin:/usr/bin:/bin",
            "TERM": "xterm-evil",
            "TMUX": "/evil,1,0",
            "TMUX_PANE": "%99",
            "CLAUDE_CONFIG_DIR": "/evil-claude",
            "ANTIGRAVITY_HOME": "/other-harness",
            "MY_SECRET": "top-secret",
        },
        "claude",
        Path("/cfg/claude"),
        Path("/cfg/run"),
        path="/opt/fleet:/usr/bin:/bin",
    )
    assert env["CLAUDE_CONFIG_DIR"] == "/cfg/claude"
    assert env["BELLHOP_RUNTIME_DIR"] == "/cfg/run"
    assert env["PATH"] == "/opt/fleet:/usr/bin:/bin"
    for forbidden in ("TERM", "TMUX", "TMUX_PANE", "MY_SECRET", "ANTIGRAVITY_HOME"):
        assert forbidden not in env

    assert "a message follows" in bootstrap_text("wake")
    assert "a message follows" not in bootstrap_text("manual")
    assert bootstrap_text("wake", marker="mk-1").startswith("mk-1 ")
    assert "cycle-123" in bootstrap_text("cycle", cycle_id="cycle-123")
    with pytest.raises(ValueError, match="printable"):
        bootstrap_text("cycle", cycle_id="bad\nid")
    assert "Scheduled start." in bootstrap_text("clock")
    assert "Scheduled start." in bootstrap_text("restart")
    assert "Operator attaching." in bootstrap_text("attach")
    assert "provider is back" in bootstrap_text("provider-return")
    assert len(safe_message("😀" * 1024).encode("utf-8")) <= ps.MESSAGE_BYTE_LIMIT


def test_caps_all_deferred_retries_at_fifteen_minutes() -> None:
    now = 1_700_000_000
    assert capped_retry(now + 10_800, now) == now + 900
    assert capped_retry(now + 120, now) == now + 120
    assert capped_retry(now - 5, now) == now + 60
    assert capped_retry(None, now, default_seconds=10) == now + 10


def test_message_and_clock_at_same_moment_share_one_start(tmp_path: Path) -> None:
    target = _target(tmp_path)
    clock = Clock()
    bh = FakeBellhop()
    entered = threading.Event()
    release = threading.Event()

    def slow_open(
        _t: StartTarget,
        _r: StartRecord,
        _argv: tuple[str, ...],
        sock: Path,
        _to: float,
        on_server: Callable[[Generation], None],
    ) -> OwnedHandle:
        on_server(Generation(200, 1_700_000_000))
        entered.set()
        release.wait(timeout=2.0)
        return OwnedHandle(200, 1_700_000_000, 210, sock)

    deps1 = Deps(**{**_deps(bh, clock).__dict__, "open_terminal": slow_open})
    deps2 = _deps(bh, clock, attempt_id="att-2")
    results: dict[str, ps.StartReply] = {}

    def run_wake() -> None:
        req = WakeRequest("demo", "wk_1", int(clock.wall()) + 30)
        results["wake"] = start_permanent(target, deps1, wake_request=req)

    thread = threading.Thread(target=run_wake)
    thread.start()
    assert entered.wait(timeout=2.0)
    results["clock"] = start_permanent(target, deps2, source="clock")
    release.set()
    thread.join(timeout=2.0)

    assert results["wake"].outcome == "started" and results["wake"].attempt_id == "att-1"
    assert results["clock"].outcome == "deferred" and results["clock"].reason == "start_in_progress"
    assert sum(1 for c in bh.calls if c[0] == "announce") == 1

    late_wake = start_permanent(
        target, deps2, wake_request=WakeRequest("demo", "wk_2", int(clock.wall()) + 30)
    )
    assert late_wake.outcome == "started" and late_wake.attempt_id == "att-1"


def test_point_a_sandboxed_wake_defers_checks_recipient_and_clock_opens_fresh_attempt(
    tmp_path: Path,
) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    bh = FakeBellhop()
    seen_recipient_flags: list[bool] = []

    def deny_policy(inp: PolicyInput) -> PolicyDecision:
        seen_recipient_flags.append(inp.require_recipient)
        return PolicyHold("not_allowed_recipient", "not allowed", permanent=True)

    denied_deps = Deps(**{**_deps(bh, clock, sandboxed=True).__dict__, "policy": deny_policy})
    denied = start_permanent(target, denied_deps, wake_request=WakeRequest("demo", "wk", now + 30))
    assert denied.outcome == "failed" and denied.reason == "not_allowed_recipient"
    assert seen_recipient_flags == [True]
    assert start_record.load(target.state_dir, "demo") is None

    # Allowed sandboxed wake stores request and answers deferred (~1 tick later).
    req = WakeRequest("demo", "wk_sb", now + 30)
    first = start_permanent(
        target, _deps(bh, clock, sandboxed=True, attempt_id="sb-req-1"), wake_request=req
    )
    assert first.outcome == "deferred" and first.retry_at == now + 300
    assert not bh.calls
    stored = start_record.load_request(target.state_dir, "demo")
    assert stored is not None and stored.state == "requested" and stored.sandboxed_request is True
    assert start_record.load(target.state_dir, "demo") is None

    # While open, a second wake also returns deferred.
    second = start_permanent(
        target, _deps(bh, clock, sandboxed=True, attempt_id="sb-req-2"), wake_request=req
    )
    assert second.outcome == "deferred" and second.retry_at == now + 300

    # Clock opens its own fresh attempt (never reuses sb-req-1) and removes the request file.
    clock.now += 300
    fulfilled = fulfill_requested(
        target, _deps(bh, clock, attempt_id="clock-fresh-1", session_id="sb-sess")
    )
    assert fulfilled is not None and fulfilled.outcome == "started"
    assert fulfilled.attempt_id == "clock-fresh-1"
    assert ("announce", "demo", "clock-fresh-1", int(clock.wall()) + 120, "sb-sess") in bh.calls
    assert start_record.load_request(target.state_dir, "demo") is None

    # Expired request file does not block a fresh direct start.
    start_record.record_path(target.state_dir, "demo").unlink()
    bh_exp = FakeBellhop()
    start_record.save_request(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="sb-exp",
            state="requested",
            source="wake",
            harness="claude",
            created_at=now - 800,
            deadline=now + 999_999,
            updated_at=now - 800,
            for_wake=True,
            sandboxed_request=True,
        ),
    )
    reply = start_permanent(target, _deps(bh_exp, clock, attempt_id="after-exp"), source="clock")
    assert reply.outcome == "started" and reply.attempt_id == "after-exp"
    assert all(c[0] != "status" for c in bh_exp.calls)


def test_point_b_failed_finish_stops_terminal_before_fail_and_unverified_blocks_next(
    tmp_path: Path,
) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    start_record.save(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="att-slow",
            state="opening",
            source="wake",
            harness="claude",
            created_at=now,
            deadline=now + 5,
            updated_at=now,
            session_id="sess-slow",
            socket=str(target.runtime_dir / "claude-demo-att-slow.tmux"),
            tmux_server=Generation(200, now),
            starter=Generation(300, now),
        ),
    )
    # 1. If stop_terminal is unverified on deadline, never call bellhop.fail and never mark failed.
    bh_u = FakeBellhop()
    stops_u: list[StartRecord] = []
    deps_u = _deps(bh_u, clock, stop_result="unverified", stops=stops_u)
    res_u = finish_attempt(target, "att-slow", 210, 200, deps_u)
    assert res_u.outcome == "deferred" and res_u.reason == "terminal_stop_unverified"
    assert stops_u and all(c[0] != "fail" for c in bh_u.calls)
    still = start_record.load(target.state_dir, "demo")
    assert still is not None and still.state == "opening"

    # 2. If Bellhop already settled live before deadline stop, mirror live and never stop terminal.
    bh_live = FakeBellhop(
        status_reply=BellhopReply(
            True,
            {
                "status": "ok",
                "attempt": {"attempt_id": "att-slow", "state": "live", "session_id": "sess-slow"},
            },
        )
    )
    stops_live: list[StartRecord] = []
    clock.now = now + 10
    res_live = finish_attempt(target, "att-slow", 210, 200, _deps(bh_live, clock, stops=stops_live))
    assert res_live.outcome == "already_running" and res_live.session_id == "sess-slow"
    assert not stops_live

    # 3. Crash recovery past deadline stops surviving terminal, then settles failed and starts fresh.
    start_record.save(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="att-stuck",
            state="opening",
            source="wake",
            harness="claude",
            created_at=now - 200,
            deadline=now - 80,
            updated_at=now - 200,
            session_id="sess-stuck",
            socket=str(target.runtime_dir / "claude-demo-att-stuck.tmux"),
            tmux_server=Generation(200, now - 200),
            starter=Generation(888, now - 200),
        ),
    )
    bh_crash = FakeBellhop(
        status_reply=BellhopReply(
            True, {"status": "ok", "attempt": {"attempt_id": "att-stuck", "state": "starting"}}
        )
    )
    stops_c: list[StartRecord] = []
    deps_c = _deps(
        bh_crash,
        clock,
        table={1: _proc(1, now, parent=0), 100: _proc(100, now), 200: _proc(200, now - 200)},
        stop_result="stopped",
        stops=stops_c,
        attempt_id="att-fresh",
    )
    restarted = start_permanent(target, deps_c, source="clock")
    assert restarted.outcome == "started" and restarted.attempt_id == "att-fresh"
    assert [r.attempt_id for r in stops_c] == ["att-stuck"]
    assert ("fail", "demo", "att-stuck", "not_ready_timeout") in bh_crash.calls

    # 4. Wrong session (attempt_mismatch) stops terminal before calling bellhop.fail.
    clock.now = now
    start_record.save(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="att-wrong",
            state="opening",
            source="wake",
            harness="claude",
            created_at=now,
            deadline=now + 10,
            updated_at=now,
            session_id="sess-wrong",
            socket=str(target.runtime_dir / "claude-demo-att-wrong.tmux"),
            tmux_server=Generation(200, now),
            starter=Generation(300, now),
        ),
    )
    bh_wrong = FakeBellhop(
        complete_reply=BellhopReply(False, {}, "attempt_mismatch", "wrong session"),
        status_reply=BellhopReply(
            True, {"status": "ok", "attempt": {"attempt_id": "att-wrong", "state": "starting"}}
        ),
    )
    stops_w: list[StartRecord] = []
    deps_w = _deps(
        bh_wrong,
        clock,
        hls={"sessions": [{"session": {"id": "sess-wrong"}, "process": {"pid": 211}}]},
        stop_result="stopped",
        stops=stops_w,
    )
    wrong = finish_attempt(target, "att-wrong", 210, 200, deps_w)
    assert clock.wall() >= now + 10
    assert wrong.outcome == "failed" and wrong.reason == "wrong_session"
    assert [r.attempt_id for r in stops_w] == ["att-wrong"]
    assert ("fail", "demo", "att-wrong", "wrong_session") in bh_wrong.calls


def test_complete_mismatch_then_success_never_stops_before_deadline(tmp_path: Path) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    start_record.save(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="att-mm-ok",
            state="opening",
            source="wake",
            harness="claude",
            created_at=now,
            deadline=now + 120,
            updated_at=now,
            session_id="sess-ok",
            socket=str(target.runtime_dir / "claude-demo-att-mm-ok.tmux"),
            tmux_server=Generation(200, now),
            starter=Generation(300, now),
        ),
    )
    replies = iter(
        [
            BellhopReply(False, {}, "attempt_mismatch", "wrong session"),
            BellhopReply(True, {"status": "ok"}),
        ]
    )
    bh = FakeBellhop()
    bh.complete = lambda *_a: next(replies)  # type: ignore[method-assign]
    stops: list[StartRecord] = []
    deps = _deps(
        bh,
        clock,
        hls={"sessions": [{"session": {"id": "sess-ok"}, "process": {"pid": 211}}]},
        stop_result="stopped",
        stops=stops,
    )
    res = finish_attempt(target, "att-mm-ok", 210, 200, deps)
    assert res.outcome == "already_running" and res.session_id == "sess-ok"
    assert clock.wall() < now + 120
    assert not stops


def test_point_c_save_failure_after_open_stops_owned_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _target(tmp_path)
    clock = Clock()
    bh = FakeBellhop()
    stopped: list[str] = []

    def open_with_stop(
        _t: StartTarget,
        _r: StartRecord,
        _argv: tuple[str, ...],
        sock: Path,
        _to: float,
        on_server: Callable[[Generation], None],
    ) -> OwnedHandle:
        try:
            on_server(Generation(200, 1_700_000_000))
        except BaseException:
            stopped.append("stopped")
            raise
        return OwnedHandle(200, 1_700_000_000, 210, sock, stop=lambda: stopped.append("stopped"))

    real_save = start_record.save

    def flaky_save(state_dir: Path, record: StartRecord) -> None:
        if record.tmux_server is not None and record.state == "opening":
            raise OSError("disk full")
        real_save(state_dir, record)

    monkeypatch.setattr(start_record, "save", flaky_save)
    deps = Deps(**{**_deps(bh, clock).__dict__, "open_terminal": open_with_stop})
    reply = start_permanent(
        target, deps, wake_request=WakeRequest("demo", "wk", int(clock.wall()) + 30)
    )
    assert reply.outcome == "deferred" and reply.reason == "spawn_unavailable"
    assert stopped == ["stopped"]
    saved = start_record.load(target.state_dir, "demo")
    assert saved is not None and saved.state == "failed" and saved.tmux_server is None


def test_point_d_passing_faults_defer_instead_of_failing_wake(tmp_path: Path) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    req = WakeRequest("demo", "wk", now + 30)

    bh_down = FakeBellhop(view_result="bellhop timed out")
    r_view = start_permanent(target, _deps(bh_down, clock), wake_request=req)
    assert r_view.outcome == "deferred" and r_view.reason == "bellhop_unavailable"

    r_pid = start_permanent(
        target,
        _deps(FakeBellhop(), clock, table={1: _proc(1, now, parent=0)}),
        wake_request=req,
    )
    assert r_pid.outcome == "deferred" and r_pid.reason == "process_table_unavailable"

    start_record.save(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="att-ps",
            state="opening",
            source="wake",
            harness="claude",
            created_at=now,
            deadline=now + 100,
            updated_at=now,
            starter=Generation(888, now),
        ),
    )

    def broken_ps(_to: float) -> Mapping[int, Process]:
        raise OSError("ps failed")

    deps_ps = Deps(**{**_deps(FakeBellhop(), clock).__dict__, "processes": broken_ps})
    r_ps = start_permanent(target, deps_ps, wake_request=req)
    assert r_ps.outcome == "deferred" and r_ps.reason == "process_table_unavailable"


def test_point_g_caps_all_active_records_and_expires_future_created_at(tmp_path: Path) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    tampered = StartRecord(
        agent="demo",
        attempt_id="att-10y",
        state="opening",
        source="wake",
        harness="claude",
        created_at=now - 130,
        deadline=now + 315_360_000,
        updated_at=now - 130,
        starter=Generation(100, now),
    )
    assert effective_deadline(tampered, 300, now) == (now - 130) + ps.DEFAULT_STARTUP_SECONDS
    start_record.save(target.state_dir, tampered)
    bh = FakeBellhop(
        status_reply=BellhopReply(
            True, {"status": "ok", "attempt": {"attempt_id": "att-10y", "state": "starting"}}
        )
    )
    reply = start_permanent(target, _deps(bh, clock, attempt_id="att-new"), source="clock")
    assert reply.outcome == "started" and reply.attempt_id == "att-new"
    assert ("fail", "demo", "att-10y", "not_ready_timeout") in bh.calls

    future = StartRecord(
        agent="demo",
        attempt_id="att-fut",
        state="opening",
        source="clock",
        harness="claude",
        created_at=now + 999_999,
        deadline=now + 999_999,
        updated_at=now + 999_999,
        starter=Generation(100, now),
    )
    assert effective_deadline(future, 300, now) == now


def test_crash_after_complete_and_corrupt_record_and_policy_hold(tmp_path: Path) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    start_record.save(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="old-att",
            state="opening",
            source="clock",
            harness="claude",
            created_at=now - 20,
            deadline=now + 100,
            updated_at=now - 19,
            session_id="old-sess",
            starter=Generation(888, now - 20),
        ),
    )
    bh = FakeBellhop(
        view_result=Snapshot("old-sess", frozenset({"old-sess"})),
        status_reply=BellhopReply(
            True,
            {
                "status": "ok",
                "attempt": {"attempt_id": "old-att", "state": "live", "session_id": "old-sess"},
            },
        ),
    )
    opened: list[tuple[str, ...]] = []
    reply = start_permanent(target, _deps(bh, clock, opened_argv=opened), source="clock")
    assert reply.outcome == "already_running" and reply.session_id == "old-sess"
    assert not opened

    path = start_record.record_path(target.state_dir, "demo")
    path.write_text("{corrupt\n", encoding="utf-8")
    os.chmod(path, 0o600)
    assert start_permanent(target, _deps(bh, clock), source="clock").reason == "record_unreadable"
    assert settle_agent(target, _deps(bh, clock)) == "unreadable"
    req_dir = start_record.requests_dir(target.state_dir)
    req_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    req_bad = start_record.request_path(target.state_dir, "demo")
    req_bad.write_text("{corrupt\n", encoding="utf-8")
    os.chmod(req_bad, 0o600)
    bad_f = fulfill_requested(target, _deps(bh, clock))
    assert bad_f is not None
    assert bad_f.outcome == "deferred" and bad_f.reason == "request_unreadable"
    assert not req_bad.exists()

    path.unlink()
    held = start_permanent(
        target,
        _deps(
            FakeBellhop(),
            clock,
            policy=PolicyHold("provider_out", "out", retry_at=now + 10_800),
        ),
        source="wake",
    )
    assert held.outcome == "deferred" and held.retry_at == now + 900


@pytest.mark.parametrize("harness", ["claude", "pi", "codex", "antigravity"])
def test_all_four_harnesses_launch_and_finish_safely(tmp_path: Path, harness: StartHarness) -> None:
    target = _target(tmp_path, harness=harness)
    clock = Clock()
    now = int(clock.wall())
    bh = FakeBellhop(
        status_reply=BellhopReply(
            True,
            {
                "status": "ok",
                "attempt": {"attempt_id": "att-h", "state": "starting", "session_id": "found-sess"},
            },
        )
    )
    opened: list[tuple[str, ...]] = []
    deps = _deps(
        bh,
        clock,
        attempt_id="att-h",
        session_id="sess-h",
        opened_argv=opened,
        hls={
            "sessions": [
                {
                    "session": {"id": "sess-h" if harness in ("claude", "pi") else "found-sess"},
                    "process": {"pid": 211},
                }
            ]
        },
    )
    reply = start_permanent(
        target, deps, wake_request=WakeRequest("demo", "wk", now + 30), source="wake"
    )
    assert reply.outcome == "started"
    argv = opened[0]
    if harness == "claude":
        assert "--session-id" in argv and "--mcp-config" in argv and "--" in argv
        assert "a message follows" in argv[-1]
    elif harness == "pi":
        assert "--session-id" in argv and "a message follows" in argv[-1]
    elif harness == "codex":
        assert argv[:3] == ("bellhop", "codex-start", "demo")
        prompt_file = Path(argv[argv.index("--prompt-file") + 1])
        assert stat.S_IMODE(prompt_file.stat().st_mode) == 0o600
        assert prompt_file.read_text(encoding="utf-8").startswith("mk-att-h ")
    else:
        assert "--prompt-interactive" in argv
        assert argv[argv.index("--prompt-interactive") + 1].startswith("mk-att-h ")

    finished = finish_attempt(target, "att-h", pane_pid=210, server_pid=200, deps=deps)
    assert finished.outcome == "already_running"
    expected_sid = "sess-h" if harness in ("claude", "pi") else "found-sess"
    assert finished.session_id == expected_sid
    assert ("complete", "demo", "att-h", expected_sid) in bh.calls


def test_late_finisher_wrong_session_and_sandbox_check(
    tmp_path: Path, short_run: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    start_record.save(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="newer",
            state="opening",
            source="clock",
            harness="claude",
            created_at=now,
            deadline=now + 120,
            updated_at=now,
            session_id="sess-new",
            tmux_server=Generation(200, now),
            starter=Generation(300, now),
        ),
    )
    bh = FakeBellhop()
    late = finish_attempt(target, "older", 210, 200, _deps(bh, clock))
    assert late.outcome == "failed" and late.reason == "superseded"
    assert not bh.calls

    assert default_sandbox_check(short_run, {"CLAUDE_CODE_SANDBOXED": "1"}) is True

    class DeniedSocket:
        def bind(self, _path: str) -> None:
            raise PermissionError("sandbox denied")

        def close(self) -> None:
            pass

    monkeypatch.setattr(socket, "socket", lambda *_args: DeniedSocket())
    assert default_sandbox_check(short_run, {}) is True
    assert start_permanent(target, _deps(bh, clock), cause="").reason == "invalid_request"
    assert start_permanent(target, _deps(bh, clock), cause="c" * 600).reason == "invalid_request"


def test_sandbox_probe_detects_tmux_socket_denial(
    short_run: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bind = socket.socket.bind

    def deny_tmux(sock: socket.socket, path: str) -> None:
        if path.endswith(".tmux"):
            raise PermissionError("sandbox denied tmux socket")
        bind(sock, path)

    monkeypatch.setattr(socket.socket, "bind", deny_tmux)
    assert default_sandbox_check(short_run, {}) is True


def test_sandbox_probe_can_bind_and_removes_its_socket(short_run: Path) -> None:
    assert default_sandbox_check(short_run, {}) is False
    assert list(short_run.iterdir()) == []


def test_fulfill_requested_ignores_forged_fields_and_settles_live(tmp_path: Path) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    start_record.save_request(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="forged-id",
            state="requested",
            source="manual",
            harness="codex",
            created_at=now,
            deadline=now + 999_999,
            updated_at=now,
            socket="/evil/socket.tmux",
            marker="evil-marker",
            session_id="evil-sess",
            tmux_server=Generation(1, 1),
            cause="evil-cause",
            for_wake=True,
            sandboxed_request=True,
        ),
    )
    bh = FakeBellhop()
    opened: list[tuple[str, ...]] = []
    reply = fulfill_requested(
        target,
        _deps(bh, clock, attempt_id="clock-owned", session_id="real-sess", opened_argv=opened),
    )
    assert reply is not None and reply.outcome == "started" and reply.attempt_id == "clock-owned"
    assert opened and "real-sess" in opened[0] and "evil-sess" not in opened[0]

    # When another starter already brought the agent up, the main record is left untouched.
    start_record.save(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="orig-live",
            state="live",
            source="clock",
            harness="claude",
            created_at=now - 50,
            deadline=now + 70,
            updated_at=now - 48,
            cause="schedule demo:1",
            session_id="live-99",
        ),
    )
    start_record.save_request(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="sb-live",
            state="requested",
            source="wake",
            harness="claude",
            created_at=now,
            deadline=now + 600,
            updated_at=now,
            for_wake=True,
            sandboxed_request=True,
        ),
    )
    bh_live = FakeBellhop(view_result=Snapshot("live-99", frozenset({"live-99"})))
    live = fulfill_requested(target, _deps(bh_live, clock))
    assert live is not None and live.outcome == "already_running" and live.session_id == "live-99"
    assert start_record.load_request(target.state_dir, "demo") is None
    kept = start_record.load(target.state_dir, "demo")
    assert kept is not None and kept.attempt_id == "orig-live" and kept.cause == "schedule demo:1"


def test_check_before_stop_defers_when_bellhop_status_unreachable(tmp_path: Path) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    start_record.save(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="att-u",
            state="opening",
            source="wake",
            harness="claude",
            created_at=now - 200,
            deadline=now - 10,
            updated_at=now - 200,
            session_id="sess-u",
            socket=str(target.runtime_dir / "claude-demo-att-u.tmux"),
            tmux_server=Generation(200, now - 200),
            starter=Generation(300, now - 200),
        ),
    )
    bh_down = FakeBellhop(
        status_reply=BellhopReply(False, {}, "bellhop_unavailable", "down", unreachable=True)
    )
    stops: list[StartRecord] = []
    res = finish_attempt(target, "att-u", 210, 200, _deps(bh_down, clock, stops=stops))
    assert res.outcome == "deferred" and res.reason == "bellhop_unavailable"
    assert not stops
    assert all(c[0] != "fail" for c in bh_down.calls)

    bh_failed = FakeBellhop(
        status_reply=BellhopReply(
            True, {"status": "ok", "attempt": {"attempt_id": "att-u", "state": "failed"}}
        )
    )
    res_unv = finish_attempt(
        target, "att-u", 210, 200, _deps(bh_failed, clock, stop_result="unverified", stops=stops)
    )
    assert res_unv.outcome == "deferred" and res_unv.reason == "terminal_stop_unverified"
    assert len(stops) == 1
    assert all(c[0] != "fail" for c in bh_failed.calls)


def test_fail_and_complete_settled_respect_lock_save_when_superseded(tmp_path: Path) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    newer = StartRecord(
        agent="demo",
        attempt_id="att-newer",
        state="opening",
        source="clock",
        harness="claude",
        created_at=now,
        deadline=now + 120,
        updated_at=now,
        session_id="sess-newer",
        starter=Generation(300, now),
    )
    older = StartRecord(
        agent="demo",
        attempt_id="att-older",
        state="opening",
        source="wake",
        harness="claude",
        created_at=now - 20,
        deadline=now + 100,
        updated_at=now - 20,
        session_id="sess-older",
        starter=Generation(250, now - 20),
    )
    start_record.save(target.state_dir, newer)
    bh_settled = FakeBellhop(
        fail_reply=BellhopReply(False, {}, "attempt_settled", "already settled"),
        complete_reply=BellhopReply(False, {}, "attempt_settled", "already settled"),
        status_reply=BellhopReply(
            True,
            {
                "status": "ok",
                "attempt": {"attempt_id": "att-older", "state": "live", "session_id": "sess-older"},
            },
        ),
    )
    deps = _deps(
        bh_settled,
        clock,
        hls={"sessions": [{"session": {"id": "sess-older"}, "process": {"pid": 211}}]},
    )
    ctx = ps._finish_ctx(target, deps)
    saved, reply = ps._fail_attempt(
        ctx, older, ("wrong_session", "mismatch"), notify_bellhop=True, lock_save=True
    )
    assert saved is None
    assert reply.outcome == "failed" and reply.reason == "superseded"
    current = start_record.load(target.state_dir, "demo")
    assert current is not None and current.attempt_id == "att-newer"

    done, comp_reply = ps._handle_complete_error(
        ctx, older, BellhopReply(False, {}, "attempt_settled", "already settled")
    )
    assert done is True
    assert comp_reply is not None and comp_reply.reason == "superseded"
    current = start_record.load(target.state_dir, "demo")
    assert current is not None and current.attempt_id == "att-newer"


def test_mirror_with_lock_save_returns_reply_for_starting_and_unknown(tmp_path: Path) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    rec = StartRecord(
        agent="demo",
        attempt_id="att-m",
        state="opening",
        source="wake",
        harness="claude",
        created_at=now - 200,
        deadline=now - 10,
        updated_at=now - 200,
        session_id="sess-m",
        starter=Generation(250, now - 200),
    )
    start_record.save(target.state_dir, rec)
    bh_starting = FakeBellhop(
        status_reply=BellhopReply(
            True, {"status": "ok", "attempt": {"attempt_id": "att-m", "state": "starting"}}
        )
    )
    ctx_s = ps._finish_ctx(target, _deps(bh_starting, clock))
    saved_s, reply_s = ps._mirror_status(ctx_s, rec, lock_save=True)
    assert saved_s is not None and saved_s.state == "failed"
    assert reply_s is not None and reply_s.outcome == "failed"

    start_record.save(target.state_dir, rec)
    ctx_u = ps._finish_ctx(target, _deps(FakeBellhop(), clock))
    saved_u, reply_u = ps._mirror_status(ctx_u, rec, lock_save=True)
    assert saved_u is not None and saved_u.state == "failed"
    assert reply_u is not None and reply_u.outcome == "failed"


def test_own_stop_error_and_transient_open_error_and_save_failure_preserve_defer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    bh = FakeBellhop()

    def broken_stop() -> None:
        raise OSError("cannot kill child")

    def open_with_broken_stop(
        _t: StartTarget,
        _r: StartRecord,
        _argv: tuple[str, ...],
        sock: Path,
        _to: float,
        on_server: Callable[[Generation], None],
    ) -> OwnedHandle:
        try:
            on_server(Generation(200, now))
        except BaseException as exc:
            try:
                broken_stop()
            except OSError as stop_exc:
                raise TransientOpenError(
                    "terminal_stop_unverified", str(stop_exc), stopped=False
                ) from exc
            raise
        return OwnedHandle(200, now, 210, sock, stop=broken_stop)

    real_save = start_record.save

    def flaky_save(state_dir: Path, record: StartRecord) -> None:
        if record.tmux_server is not None and record.state == "opening":
            raise OSError("disk full")
        real_save(state_dir, record)

    monkeypatch.setattr(start_record, "save", flaky_save)
    deps_stop = Deps(**{**_deps(bh, clock).__dict__, "open_terminal": open_with_broken_stop})
    r_stop = start_permanent(target, deps_stop, wake_request=WakeRequest("demo", "wk", now + 30))
    assert r_stop.outcome == "deferred" and r_stop.reason == "terminal_stop_unverified"
    assert all(c[0] != "fail" for c in bh.calls)
    blocked = start_permanent(target, _deps(bh, clock), source="clock")
    assert blocked.outcome == "deferred" and blocked.reason == "start_in_progress"
    monkeypatch.setattr(start_record, "save", real_save)
    start_record.record_path(target.state_dir, "demo").unlink()

    def raise_ps_error(
        _t: StartTarget,
        _r: StartRecord,
        _argv: tuple[str, ...],
        _sock: Path,
        _to: float,
        _on_server: Callable[[Generation], None],
    ) -> OwnedHandle:
        raise TransientOpenError("process_table_unavailable", "ps failed", stopped=True)

    bh_ok = FakeBellhop()
    stops_redundant: list[StartRecord] = []
    deps_ps = Deps(
        **{
            **_deps(bh_ok, clock, stop_result="unverified", stops=stops_redundant).__dict__,
            "open_terminal": raise_ps_error,
        }
    )
    r_ps = start_permanent(target, deps_ps, source="clock")
    assert r_ps.outcome == "deferred" and r_ps.reason == "process_table_unavailable"
    assert not stops_redundant
    assert any(c[0] == "fail" for c in bh_ok.calls)

    # Exhausted budget after abort_owned still avoids _stop_before_fail (never terminal_stop_unverified).
    def raise_late_budget(
        _t: StartTarget,
        _r: StartRecord,
        _argv: tuple[str, ...],
        _sock: Path,
        _to: float,
        _on_server: Callable[[Generation], None],
    ) -> OwnedHandle:
        clock.mono += 60.0
        raise TransientOpenError("lock_busy", "deadline expired after open", stopped=True)

    deps_late = Deps(
        **{
            **_deps(FakeBellhop(), clock, stop_result="unverified", stops=stops_redundant).__dict__,
            "open_terminal": raise_late_budget,
        }
    )
    r_late = start_permanent(target, deps_late, source="clock")
    assert r_late.outcome == "deferred" and r_late.reason == "lock_busy"
    assert not stops_redundant


def test_unstopped_transient_open_error_and_live_race_preserve_reply(tmp_path: Path) -> None:
    target = _target(tmp_path)
    clock = Clock()

    def raise_ps_error(
        _t: StartTarget,
        _r: StartRecord,
        _argv: tuple[str, ...],
        _sock: Path,
        _to: float,
        _on_server: Callable[[Generation], None],
    ) -> OwnedHandle:
        raise TransientOpenError("process_table_unavailable", "ps failed", stopped=True)

    def raise_unstopped(
        _t: StartTarget,
        _r: StartRecord,
        _argv: tuple[str, ...],
        _sock: Path,
        _to: float,
        _on_server: Callable[[Generation], None],
    ) -> OwnedHandle:
        raise TransientOpenError("terminal_stop_unverified", "stop failed", stopped=False)

    bh_no_fail = FakeBellhop()
    deps_un = Deps(**{**_deps(bh_no_fail, clock).__dict__, "open_terminal": raise_unstopped})
    r_un = start_permanent(target, deps_un, source="clock")
    assert r_un.outcome == "deferred" and r_un.reason == "terminal_stop_unverified"
    assert all(c[0] != "fail" for c in bh_no_fail.calls)

    # attempt_settled -> live in _defer_after_fail preserves already_running.
    start_record.record_path(target.state_dir, "demo").unlink()
    bh_live_race = FakeBellhop(
        fail_reply=BellhopReply(False, {}, "attempt_settled", "already live"),
        status_reply=BellhopReply(
            True,
            {
                "status": "ok",
                "attempt": {"attempt_id": "att-1", "state": "live", "session_id": "sess-live"},
            },
        ),
    )
    r_live = start_permanent(
        target,
        Deps(**{**_deps(bh_live_race, clock).__dict__, "open_terminal": raise_ps_error}),
        source="clock",
    )
    assert r_live.outcome == "already_running" and r_live.session_id == "sess-live"


def test_fulfill_requested_preserves_queued_record_when_save_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    queued = StartRecord(
        agent="demo",
        attempt_id="sb-keep",
        state="requested",
        source="wake",
        harness="claude",
        created_at=now,
        deadline=now + 600,
        updated_at=now,
        for_wake=True,
        sandboxed_request=True,
    )
    start_record.save_request(target.state_dir, queued)

    def fail_save(_state_dir: Path, _record: StartRecord) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(start_record, "save", fail_save)
    with pytest.raises(OSError, match="disk full"):
        fulfill_requested(target, _deps(FakeBellhop(), clock, attempt_id="clock-new"))
    still = start_record.load_request(target.state_dir, "demo")
    assert still is not None and still.attempt_id == "sb-keep" and still.sandboxed_request is True


def test_living_terminal_blocks_settlement_and_gone_terminal_settles_at_once(
    tmp_path: Path,
) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    start_record.save(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="att-live-srv",
            state="opening",
            source="wake",
            harness="claude",
            created_at=now,
            deadline=now + 120,
            updated_at=now,
            session_id="sess-live-srv",
            socket=str(target.runtime_dir / "claude-demo-att-live-srv.tmux"),
            tmux_server=Generation(200, now),
            starter=None,
        ),
    )
    bh_alive = FakeBellhop(
        status_reply=BellhopReply(
            True, {"status": "ok", "attempt": {"attempt_id": "att-live-srv", "state": "starting"}}
        )
    )
    stops_alive: list[StartRecord] = []
    # Finisher unknown (starter=None) and terminal alive -> start_in_progress, nothing stopped.
    reply_alive = start_permanent(
        target,
        _deps(
            bh_alive,
            clock,
            table={1: _proc(1, now, parent=0), 100: _proc(100, now), 200: _proc(200, now)},
            stops=stops_alive,
        ),
        source="clock",
    )
    assert reply_alive.outcome == "deferred" and reply_alive.reason == "start_in_progress"
    assert not stops_alive
    assert not bh_alive.calls

    # Terminal gone (even with starter alive) -> settled at once before deadline.
    start_record.save(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="att-gone-srv",
            state="opening",
            source="wake",
            harness="claude",
            created_at=now,
            deadline=now + 120,
            updated_at=now,
            session_id="sess-gone-srv",
            socket=str(target.runtime_dir / "claude-demo-att-gone-srv.tmux"),
            tmux_server=Generation(200, now),
            starter=Generation(100, now),
        ),
    )
    bh_gone = FakeBellhop(
        status_reply=BellhopReply(
            True, {"status": "ok", "attempt": {"attempt_id": "att-gone-srv", "state": "starting"}}
        )
    )
    stops_gone: list[StartRecord] = []
    reply_gone = start_permanent(
        target,
        _deps(
            bh_gone,
            clock,
            table={1: _proc(1, now, parent=0), 100: _proc(100, now)},
            stop_result="gone",
            stops=stops_gone,
            attempt_id="att-after-gone",
        ),
        source="clock",
    )
    assert reply_gone.outcome == "started" and reply_gone.attempt_id == "att-after-gone"
    assert not stops_gone
    assert ("fail", "demo", "att-gone-srv", "crashed") in bh_gone.calls


def test_binding_unclear_defers_and_keeps_sandbox_request(tmp_path: Path) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    bh = FakeBellhop(
        view_result=Snapshot(None, frozenset(), blocked="live binding not confirmed reachable")
    )
    direct = start_permanent(
        target, _deps(bh, clock), wake_request=WakeRequest("demo", "wk", now + 30)
    )
    assert direct.outcome == "deferred" and direct.reason == "binding_unclear"
    assert direct.retry_at is not None and direct.retry_at <= now + 900

    start_record.save_request(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="sb-unclear",
            state="requested",
            source="wake",
            harness="claude",
            created_at=now,
            deadline=now + 600,
            updated_at=now,
            for_wake=True,
            sandboxed_request=True,
        ),
    )
    fulfilled = fulfill_requested(target, _deps(bh, clock))
    assert fulfilled is not None
    assert fulfilled.outcome == "deferred" and fulfilled.reason == "binding_unclear"
    still = start_record.load_request(target.state_dir, "demo")
    assert still is not None and still.state == "requested" and still.attempt_id == "sb-unclear"


@pytest.mark.parametrize(
    ("step", "bellhop_state", "table_mode", "expected_outcome", "expected_stops", "max_sessions"),
    [
        ("none", "none", "alive_all", "started", 0, 1),
        ("pre_before_announce_dead_starter", "unknown", "no_starter", "started", 0, 1),
        ("pre_after_announce_dead_starter", "starting", "no_starter", "started", 0, 1),
        ("announced_before_on_server_dead_starter", "starting", "no_starter", "started", 0, 1),
        ("opening_no_tmux_server_legacy", "starting", "no_starter", "deferred", 0, 0),
        ("opening_legacy_bellhop_failed", "failed", "no_starter", "deferred", 0, 0),
        ("opening_with_server_alive_no_finisher", "starting", "server_only", "deferred", 0, 0),
        ("opening_with_server_gone_alive_starter", "starting", "starter_only", "started", 0, 1),
        (
            "opening_first_ps_missing_server_second_alive",
            "starting",
            "flaky_server",
            "deferred",
            0,
            0,
        ),
        (
            "pre_first_ps_missing_starter_second_alive",
            "starting",
            "flaky_starter",
            "deferred",
            0,
            0,
        ),
        ("opening_both_ps_missing_server", "starting", "starter_only", "started", 0, 1),
        ("opening_with_server_past_deadline_alive", "starting", "expired_server", "started", 1, 1),
        ("opening_after_bellhop_failed_expired", "failed", "expired_server", "started", 1, 1),
        ("opening_pruned_attempt_view_live", "unknown", "expired_server", "already_running", 0, 0),
        (
            "opening_bellhop_failed_rebound_view_live",
            "failed",
            "expired_server",
            "already_running",
            0,
            0,
        ),
        ("opening_expired_view_unreachable", "starting", "expired_server", "deferred", 0, 0),
        ("opening_expired_view_blocked", "starting", "expired_server", "deferred", 0, 0),
        ("opening_with_server_incomplete_ps", "starting", "empty_table", "deferred", 0, 0),
        ("opening_after_complete_live", "live", "starter_only", "already_running", 0, 0),
        ("opening_after_complete_live_expired", "live", "expired_server", "already_running", 0, 0),
        ("opening_after_complete_live_empty_ps", "live", "empty_table", "deferred", 0, 0),
        (
            "opening_after_complete_alive_before_deadline",
            "live",
            "server_only",
            "deferred",
            0,
            0,
        ),
        ("live_saved", "live", "server_only", "already_running", 0, 0),
        ("sandbox_req_open", "none", "alive_all", "started", 0, 1),
        ("sandbox_req_expired", "none", "alive_all", "started", 0, 1),
    ],
)
def test_crash_between_every_two_saves_matrix(  # noqa: PLR0913, PLR0917
    tmp_path: Path,
    step: str,
    bellhop_state: str,
    table_mode: str,
    expected_outcome: str,
    expected_stops: int,
    max_sessions: int,
) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    sock = str(target.runtime_dir / "claude-demo-old-att.tmux")
    created = now - 200 if table_mode == "expired_server" else now - 10
    deadline = now - 80 if table_mode == "expired_server" else now + 110
    records: dict[str, StartRecord] = {
        "pre_before_announce_dead_starter": StartRecord(
            agent="demo",
            attempt_id="old-att",
            state="requested",
            source="wake",
            harness="claude",
            created_at=created,
            deadline=deadline,
            updated_at=created,
            starter=Generation(888, created),
        ),
        "pre_after_announce_dead_starter": StartRecord(
            agent="demo",
            attempt_id="old-att",
            state="requested",
            source="wake",
            harness="claude",
            created_at=created,
            deadline=deadline,
            updated_at=created,
            starter=Generation(888, created),
        ),
        "announced_before_on_server_dead_starter": StartRecord(
            agent="demo",
            attempt_id="old-att",
            state="announced",
            source="wake",
            harness="claude",
            created_at=created,
            deadline=deadline,
            updated_at=created,
            session_id="old-sess",
            starter=Generation(888, created),
        ),
        "opening_no_tmux_server_legacy": StartRecord(
            agent="demo",
            attempt_id="old-att",
            state="opening",
            source="wake",
            harness="claude",
            created_at=created,
            deadline=deadline,
            updated_at=created,
            session_id="old-sess",
            socket=sock,
            tmux_server=None,
            starter=Generation(888, created),
        ),
        "opening_with_server_alive_no_finisher": StartRecord(
            agent="demo",
            attempt_id="old-att",
            state="opening",
            source="wake",
            harness="claude",
            created_at=created,
            deadline=deadline,
            updated_at=created,
            session_id="old-sess",
            socket=sock,
            tmux_server=Generation(200, created),
            starter=None,
        ),
        "opening_with_server_gone_alive_starter": StartRecord(
            agent="demo",
            attempt_id="old-att",
            state="opening",
            source="wake",
            harness="claude",
            created_at=created,
            deadline=deadline,
            updated_at=created,
            session_id="old-sess",
            socket=sock,
            tmux_server=Generation(200, created),
            starter=Generation(100, now),
        ),
        "opening_first_ps_missing_server_second_alive": StartRecord(
            agent="demo",
            attempt_id="old-att",
            state="opening",
            source="wake",
            harness="claude",
            created_at=created,
            deadline=deadline,
            updated_at=created,
            session_id="old-sess",
            socket=sock,
            tmux_server=Generation(200, created),
            starter=Generation(888, created),
        ),
        "pre_first_ps_missing_starter_second_alive": StartRecord(
            agent="demo",
            attempt_id="old-att",
            state="requested",
            source="wake",
            harness="claude",
            created_at=created,
            deadline=deadline,
            updated_at=created,
            starter=Generation(888, created),
        ),
        "opening_both_ps_missing_server": StartRecord(
            agent="demo",
            attempt_id="old-att",
            state="opening",
            source="wake",
            harness="claude",
            created_at=created,
            deadline=deadline,
            updated_at=created,
            session_id="old-sess",
            socket=sock,
            tmux_server=Generation(200, created),
            starter=Generation(888, created),
        ),
        "opening_with_server_past_deadline_alive": StartRecord(
            agent="demo",
            attempt_id="old-att",
            state="opening",
            source="wake",
            harness="claude",
            created_at=created,
            deadline=deadline,
            updated_at=created,
            session_id="old-sess",
            socket=sock,
            tmux_server=Generation(200, created),
            starter=Generation(888, created),
        ),
        "opening_with_server_incomplete_ps": StartRecord(
            agent="demo",
            attempt_id="old-att",
            state="opening",
            source="wake",
            harness="claude",
            created_at=created,
            deadline=deadline,
            updated_at=created,
            session_id="old-sess",
            socket=sock,
            tmux_server=Generation(200, created),
            starter=None,
        ),
        "opening_legacy_bellhop_failed": StartRecord(
            agent="demo",
            attempt_id="old-att",
            state="opening",
            source="wake",
            harness="claude",
            created_at=created,
            deadline=deadline,
            updated_at=created,
            session_id="old-sess",
            socket=sock,
            tmux_server=None,
            starter=Generation(888, created),
        ),
        "opening_after_bellhop_failed_expired": StartRecord(
            agent="demo",
            attempt_id="old-att",
            state="opening",
            source="wake",
            harness="claude",
            created_at=created,
            deadline=deadline,
            updated_at=created,
            session_id="old-sess",
            socket=sock,
            tmux_server=Generation(200, created),
            starter=Generation(888, created),
        ),
        "opening_pruned_attempt_view_live": StartRecord(
            agent="demo",
            attempt_id="old-att",
            state="opening",
            source="wake",
            harness="claude",
            created_at=created,
            deadline=deadline,
            updated_at=created,
            session_id="old-sess",
            socket=sock,
            tmux_server=Generation(200, created),
            starter=Generation(888, created),
        ),
        "opening_bellhop_failed_rebound_view_live": StartRecord(
            agent="demo",
            attempt_id="old-att",
            state="opening",
            source="wake",
            harness="claude",
            created_at=created,
            deadline=deadline,
            updated_at=created,
            session_id="old-sess",
            socket=sock,
            tmux_server=Generation(200, created),
            starter=Generation(888, created),
        ),
        "opening_expired_view_unreachable": StartRecord(
            agent="demo",
            attempt_id="old-att",
            state="opening",
            source="wake",
            harness="claude",
            created_at=created,
            deadline=deadline,
            updated_at=created,
            session_id="old-sess",
            socket=sock,
            tmux_server=Generation(200, created),
            starter=Generation(888, created),
        ),
        "opening_expired_view_blocked": StartRecord(
            agent="demo",
            attempt_id="old-att",
            state="opening",
            source="wake",
            harness="claude",
            created_at=created,
            deadline=deadline,
            updated_at=created,
            session_id="old-sess",
            socket=sock,
            tmux_server=Generation(200, created),
            starter=Generation(888, created),
        ),
        "opening_after_complete_live_expired": StartRecord(
            agent="demo",
            attempt_id="old-att",
            state="opening",
            source="wake",
            harness="claude",
            created_at=created,
            deadline=deadline,
            updated_at=created,
            session_id="old-sess",
            socket=sock,
            tmux_server=Generation(200, created),
            starter=Generation(888, created),
        ),
        "opening_after_complete_live_empty_ps": StartRecord(
            agent="demo",
            attempt_id="old-att",
            state="opening",
            source="wake",
            harness="claude",
            created_at=created,
            deadline=deadline,
            updated_at=created,
            session_id="old-sess",
            socket=sock,
            tmux_server=Generation(200, created),
            starter=Generation(888, created),
        ),
        "opening_after_complete_live": StartRecord(
            agent="demo",
            attempt_id="old-att",
            state="opening",
            source="wake",
            harness="claude",
            created_at=created,
            deadline=deadline,
            updated_at=created,
            session_id="old-sess",
            socket=sock,
            tmux_server=Generation(200, created),
            starter=Generation(888, created),
        ),
        "opening_after_complete_alive_before_deadline": StartRecord(
            agent="demo",
            attempt_id="old-att",
            state="opening",
            source="wake",
            harness="claude",
            created_at=created,
            deadline=deadline,
            updated_at=created,
            session_id="old-sess",
            socket=sock,
            tmux_server=Generation(200, created),
            starter=Generation(888, created),
        ),
        "live_saved": StartRecord(
            agent="demo",
            attempt_id="old-att",
            state="live",
            source="wake",
            harness="claude",
            created_at=created,
            deadline=deadline,
            updated_at=created,
            session_id="old-sess",
        ),
        "sandbox_req_open": StartRecord(
            agent="demo",
            attempt_id="sb-open",
            state="requested",
            source="wake",
            harness="claude",
            created_at=now - 10,
            deadline=now + 600,
            updated_at=now - 10,
            for_wake=True,
            sandboxed_request=True,
        ),
        "sandbox_req_expired": StartRecord(
            agent="demo",
            attempt_id="sb-exp",
            state="requested",
            source="wake",
            harness="claude",
            created_at=now - 800,
            deadline=now - 100,
            updated_at=now - 800,
            for_wake=True,
            sandboxed_request=True,
        ),
    }
    if step in records:
        start_record.save(target.state_dir, records[step])
    tables: dict[str, Mapping[int, Process]] = {
        "alive_all": {1: _proc(1, now, parent=0), 100: _proc(100, now), 200: _proc(200, now)},
        "no_starter": {1: _proc(1, now, parent=0), 100: _proc(100, now)},
        "server_only": {1: _proc(1, now, parent=0), 100: _proc(100, now), 200: _proc(200, created)},
        "starter_only": {1: _proc(1, now, parent=0), 100: _proc(100, now)},
        "expired_server": {
            1: _proc(1, now, parent=0),
            100: _proc(100, now),
            200: _proc(200, created),
        },
        "empty_table": {},
    }
    bh = _matrix_bellhop(step, bellhop_state)
    stops: list[StartRecord] = []
    opened: list[tuple[str, ...]] = []
    deps = Deps(
        **{
            **_deps(
                bh,
                clock,
                table=tables.get(table_mode),
                stop_result="stopped" if table_mode == "expired_server" else "gone",
                stops=stops,
                opened_argv=opened,
                attempt_id="new-att",
            ).__dict__,
            **(
                {"processes": _flaky_processes(table_mode, now, created)}
                if table_mode in ("flaky_server", "flaky_starter")
                else {}
            ),
        }
    )
    reply = start_permanent(target, deps, source="clock")
    assert reply.outcome == expected_outcome
    assert len(stops) == expected_stops
    assert len(opened) == max_sessions
    if bellhop_state in ("live", "failed") or expected_outcome == "deferred":
        assert all(c[0] != "fail" for c in bh.calls)
    if step in (
        "opening_after_complete_live",
        "opening_after_complete_live_expired",
        "opening_pruned_attempt_view_live",
        "opening_bellhop_failed_rebound_view_live",
    ):
        saved_after = start_record.load(target.state_dir, "demo")
        assert saved_after is not None and saved_after.state == "live"


def _matrix_bellhop(step: str, bellhop_state: str) -> FakeBellhop:
    statuses: dict[str, BellhopReply | None] = {
        "live": BellhopReply(
            True,
            {
                "status": "ok",
                "attempt": {"attempt_id": "old-att", "state": "live", "session_id": "old-sess"},
            },
        ),
        "failed": BellhopReply(
            True, {"status": "ok", "attempt": {"attempt_id": "old-att", "state": "failed"}}
        ),
        "starting": BellhopReply(
            True, {"status": "ok", "attempt": {"attempt_id": "old-att", "state": "starting"}}
        ),
    }
    views: dict[str, Snapshot | str] = {
        "opening_pruned_attempt_view_live": Snapshot("pruned-live", frozenset({"pruned-live"})),
        "opening_bellhop_failed_rebound_view_live": Snapshot(
            "rebound-live", frozenset({"rebound-live"})
        ),
        "opening_expired_view_unreachable": "bellhop view down",
        "opening_expired_view_blocked": Snapshot(None, frozenset(), blocked="unclear"),
    }
    default_view = (
        Snapshot("old-sess", frozenset({"old-sess"}))
        if bellhop_state == "live"
        else Snapshot(None, frozenset())
    )
    return FakeBellhop(
        view_result=views.get(step, default_view), status_reply=statuses.get(bellhop_state)
    )


def _flaky_processes(
    table_mode: str, now: int, created: int
) -> Callable[[float], Mapping[int, Process]]:
    missing = {1: _proc(1, now, parent=0), 100: _proc(100, now)}
    pid = 200 if table_mode == "flaky_server" else 888
    present = {1: _proc(1, now, parent=0), 100: _proc(100, now), pid: _proc(pid, created)}
    seq = iter([missing, present])
    return lambda _to: next(seq, present)


def test_single_classification_table_for_codes_and_exceptions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())

    for code in ("hls_unavailable", "no_route", "store_error", "future_unknown_code"):
        bh = FakeBellhop(announce_reply=BellhopReply(False, {}, code, f"{code} detail"))
        reply = start_permanent(target, _deps(bh, clock), source="clock")
        assert reply.outcome == "deferred" and reply.reason == "bellhop_unavailable"

    bh_perm = FakeBellhop(
        announce_reply=BellhopReply(False, {}, "invalid_config", "bad agent config")
    )
    assert start_permanent(target, _deps(bh_perm, clock), source="clock").outcome == "failed"

    # Terminal TimeoutError, FileExistsError (no stop), relay OSError, finisher TimeoutError.
    def raise_exc(exc: BaseException) -> Callable[..., OwnedHandle]:
        def inner(
            _t: StartTarget,
            _r: StartRecord,
            _a: tuple[str, ...],
            _s: Path,
            _to: float,
            _cb: Callable[[Generation], None],
        ) -> OwnedHandle:
            raise exc

        return inner

    stops: list[StartRecord] = []
    r_to = start_permanent(
        target,
        Deps(
            **{
                **_deps(FakeBellhop(), clock, stops=stops).__dict__,
                "open_terminal": raise_exc(TimeoutError("tmux timeout")),
            }
        ),
        source="clock",
    )
    assert r_to.outcome == "deferred" and r_to.reason == "timeout"
    assert not stops

    r_exists = start_permanent(
        target,
        Deps(
            **{
                **_deps(FakeBellhop(), clock, stops=stops).__dict__,
                "open_terminal": raise_exc(FileExistsError("socket already exists")),
            }
        ),
        source="clock",
    )
    assert r_exists.outcome == "deferred" and r_exists.reason == "spawn_unavailable"
    assert not stops

    relay_target = StartTarget(
        **{
            **target.__dict__,
            "export_claude_relay": lambda _r, _e, _t: (_ for _ in ()).throw(
                TimeoutError("relay timed out")
            ),
        }
    )
    assert start_permanent(relay_target, _deps(FakeBellhop(), clock), source="clock").outcome == (
        "deferred"
    )

    finisher_stops: list[str] = []

    def open_fin(
        _t: StartTarget,
        _r: StartRecord,
        _a: tuple[str, ...],
        sock: Path,
        _to: float,
        on_server: Callable[[Generation], None],
    ) -> OwnedHandle:
        on_server(Generation(200, now))
        return OwnedHandle(200, now, 210, sock, stop=lambda: finisher_stops.append("stopped"))

    def broken_finisher(*_a: object) -> Generation | None:
        raise OSError("fork failed")

    r_fin = start_permanent(
        target,
        Deps(
            **{
                **_deps(FakeBellhop(), clock).__dict__,
                "open_terminal": open_fin,
                "spawn_finisher": broken_finisher,
            }
        ),
        source="clock",
    )
    assert r_fin.outcome == "deferred" and r_fin.reason == "spawn_unavailable"
    assert finisher_stops == ["stopped"]

    # Record load OSError defers; non-permanent complete error retries instead of killing.
    def broken_load(_s: Path, _a: str) -> StartRecord | None:
        raise OSError("storage glitch")

    monkeypatch.setattr(start_record, "load", broken_load)
    assert start_permanent(target, _deps(FakeBellhop(), clock), source="clock").outcome == (
        "deferred"
    )

    ctx = ps._finish_ctx(target, _deps(FakeBellhop(), clock))
    done, _ = ps._handle_complete_error(
        ctx,
        StartRecord(
            agent="demo",
            attempt_id="a1",
            state="opening",
            source="wake",
            harness="claude",
            created_at=now,
            deadline=now + 120,
            updated_at=now,
        ),
        BellhopReply(False, {}, "store_error", "sqlite busy"),
    )
    assert done is False


def test_poll_finish_checks_bellhop_before_stop_and_ignores_incomplete_table(
    tmp_path: Path,
) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    rec = StartRecord(
        agent="demo",
        attempt_id="att-lost",
        state="opening",
        source="wake",
        harness="claude",
        created_at=now,
        deadline=now + 10,
        updated_at=now,
        session_id="sess-lost",
        socket=str(target.runtime_dir / "claude-demo-att-lost.tmux"),
        tmux_server=Generation(200, now),
        starter=Generation(300, now),
    )
    start_record.save(target.state_dir, rec)
    bh_live = FakeBellhop(
        status_reply=BellhopReply(
            True,
            {
                "status": "ok",
                "attempt": {"attempt_id": "att-lost", "state": "live", "session_id": "sess-lost"},
            },
        )
    )
    stops: list[StartRecord] = []
    # Server missing in both complete tables -> asks Bellhop first -> mirrors live, stops nothing.
    res = finish_attempt(
        target,
        "att-lost",
        210,
        200,
        _deps(
            bh_live, clock, table={1: _proc(1, now, parent=0), 100: _proc(100, now)}, stops=stops
        ),
    )
    assert res.outcome == "already_running" and res.session_id == "sess-lost"
    assert not stops

    # Contradicting tables (first missing server, confirm shows server alive) -> never stops.
    start_record.save(target.state_dir, rec)
    full_table = {
        1: _proc(1, now, parent=0),
        100: _proc(100, now),
        200: _proc(200, now),
        210: _proc(210, now, parent=200),
        211: _proc(211, now, parent=210),
    }
    tables = iter([{1: _proc(1, now, parent=0), 100: _proc(100, now)}, full_table])
    bh_hls = FakeBellhop(complete_reply=BellhopReply(True, {"status": "ok"}))
    deps_c = Deps(
        **{
            **_deps(
                bh_hls,
                clock,
                hls={"sessions": [{"session": {"id": "sess-lost"}, "process": {"pid": 211}}]},
                stops=stops,
            ).__dict__,
            "processes": lambda _to: next(tables, full_table),
        }
    )
    res_c = finish_attempt(target, "att-lost", 210, 200, deps_c)
    assert res_c.outcome == "already_running" and not stops


def test_untrusted_stored_request_ignores_for_wake_and_attempt_id_bootstrap_cleanup(
    tmp_path: Path,
) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())

    # Forged for_wake=False still uses source="wake" + require_recipient=True, and never deletes victim.
    start_record.save_request(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="victim-att",
            state="requested",
            source="clock",
            harness="claude",
            created_at=now - 800,
            deadline=now - 10,
            updated_at=now - 800,
            for_wake=False,
            sandboxed_request=True,
        ),
    )
    victim = start_record.starts_dir(target.state_dir) / "demo" / "victim-att" / "bootstrap.txt"
    victim.parent.mkdir(parents=True)
    victim.write_text("keep me", encoding="utf-8")
    fulfill_requested(target, _deps(FakeBellhop(), clock))
    assert victim.exists()

    seen: list[PolicyInput] = []

    def cap_policy(inp: PolicyInput) -> PolicyDecision:
        seen.append(inp)
        return None

    start_record.save_request(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="victim-att",
            state="requested",
            source="manual",
            harness="claude",
            created_at=now,
            deadline=now + 600,
            updated_at=now,
            cause="forged-cause",
            for_wake=False,
            sandboxed_request=True,
        ),
    )
    res = fulfill_requested(
        target,
        Deps(
            **{**_deps(FakeBellhop(), clock, attempt_id="clock-new").__dict__, "policy": cap_policy}
        ),
    )
    assert res is not None and res.outcome == "started" and res.attempt_id == "clock-new"
    assert seen and seen[0].source == "wake" and seen[0].require_recipient is True
    assert victim.exists()


def test_time_rereads_to_json_guard_and_cleanup_reserve(tmp_path: Path) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())

    # StartReply.to_json never emits past deadline or retry_at when given now.
    stale_started = ps.StartReply("started", attempt_id="a1", deadline=now)
    payload_s = stale_started.to_json(request_id="wk", wake=True, now=now)
    assert payload_s["outcome"] == "deferred" and payload_s["retry_at"] != format_utc(now)
    stale_def = ps.StartReply("deferred", retry_at=now - 5, reason="busy", message="busy")
    payload_d = stale_def.to_json(request_id="wk", wake=True, now=now)
    assert parse_utc(str(payload_d["retry_at"])) > now

    # Stored request with 1 s left and a 2 s view refuses request_expired instead of opening.
    start_record.save_request(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="sb-1s",
            state="requested",
            source="wake",
            harness="claude",
            created_at=now - 719,
            deadline=now + 1,
            updated_at=now - 719,
            for_wake=True,
            sandboxed_request=True,
        ),
    )
    bh_slow = FakeBellhop()
    orig_view = bh_slow.view

    def slow_view(agent: str, timeout: float) -> Snapshot | str:
        clock.now += 2.0
        clock.mono += 2.0
        return orig_view(agent, timeout)

    bh_slow.view = slow_view  # type: ignore[method-assign]
    opened: list[tuple[str, ...]] = []
    exp = fulfill_requested(target, _deps(bh_slow, clock, opened_argv=opened))
    assert exp is not None and exp.outcome == "failed" and exp.reason == "request_expired"
    assert not opened

    # View 10 s + ps 10 s leaves < 10 s (5 s open + 5 s reserve) -> deferred without opening.
    clock2 = Clock()
    bh_10 = FakeBellhop()

    def view_10(agent: str, timeout: float) -> Snapshot | str:
        clock2.now += 10.0
        clock2.mono += 10.0
        return Snapshot(None, frozenset())

    def ps_10(_to: float) -> Mapping[int, Process]:
        clock2.now += 10.0
        clock2.mono += 10.0
        return {1: _proc(1, int(clock2.wall()), parent=0), 100: _proc(100, int(clock2.wall()))}

    bh_10.view = view_10  # type: ignore[method-assign]
    opened2: list[tuple[str, ...]] = []
    deps_budget = Deps(
        **{
            **_deps(bh_10, clock2, opened_argv=opened2).__dict__,
            "processes": ps_10,
        }
    )
    res_budget = start_permanent(
        target, deps_budget, wake_request=WakeRequest("demo", "wk_b", int(clock2.wall()) + 30)
    )
    assert res_budget.outcome == "deferred" and res_budget.reason == "timeout"
    assert not opened2

    # settle_existing re-reads now after slow ps so started never carries a past deadline.
    clock3 = Clock()
    now3 = int(clock3.wall())
    start_record.save(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="att-exp-ps",
            state="opening",
            source="wake",
            harness="claude",
            created_at=now3,
            deadline=now3 + 5,
            updated_at=now3,
            session_id="sess-e",
            socket=str(target.runtime_dir / "claude-demo-att-exp-ps.tmux"),
            tmux_server=Generation(200, now3),
            starter=None,
        ),
    )

    def slow_ps_past(_to: float) -> Mapping[int, Process]:
        clock3.now += 6.0
        clock3.mono += 6.0
        return {1: _proc(1, now3, parent=0), 100: _proc(100, now3), 200: _proc(200, now3)}

    bh_st = FakeBellhop(
        status_reply=BellhopReply(
            True, {"status": "ok", "attempt": {"attempt_id": "att-exp-ps", "state": "starting"}}
        )
    )
    deps_st = Deps(
        **{**_deps(bh_st, clock3, stop_result="stopped").__dict__, "processes": slow_ps_past}
    )
    res_st = start_permanent(target, deps_st, wake_request=WakeRequest("demo", "wk_s", now3 + 30))
    assert res_st.outcome == "started" and res_st.attempt_id == "att-1"
    assert ("fail", "demo", "att-exp-ps", "not_ready_timeout") in bh_st.calls


@pytest.mark.parametrize(
    ("path", "bellhop_status", "view_kind"),
    [
        (path, bellhop_status, view_kind)
        for path in ("settle_agent", "finish_attempt")
        for bellhop_status in ("attempt_unknown", "failed")
        for view_kind in ("live", "blocked", "unreachable")
    ],
)
def test_twelve_view_guard_combinations_never_stop_before_checking_view(
    tmp_path: Path, path: str, bellhop_status: str, view_kind: str
) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    start_record.save(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="att-vg",
            state="opening",
            source="wake",
            harness="claude",
            created_at=now - 200,
            deadline=now - 10,
            updated_at=now - 200,
            session_id="old-sess",
            socket=str(target.runtime_dir / "claude-demo-att-vg.tmux"),
            tmux_server=Generation(200, now - 200),
            starter=Generation(888, now - 200),
        ),
    )
    status_reply = (
        BellhopReply(False, {}, "attempt_unknown", "unknown")
        if bellhop_status == "attempt_unknown"
        else BellhopReply(
            True, {"status": "ok", "attempt": {"attempt_id": "att-vg", "state": "failed"}}
        )
    )
    view_res: Snapshot | str = (
        Snapshot("bound-live", frozenset({"bound-live"}))
        if view_kind == "live"
        else Snapshot(None, frozenset(), blocked="unclear")
        if view_kind == "blocked"
        else "view unreachable"
    )
    bh = FakeBellhop(view_result=view_res, status_reply=status_reply)
    stops: list[StartRecord] = []
    deps = _deps(
        bh,
        clock,
        table={1: _proc(1, now, parent=0), 100: _proc(100, now), 200: _proc(200, now - 200)},
        stop_result="stopped",
        stops=stops,
    )
    if path == "settle_agent":
        outcome = settle_agent(target, deps)
        assert outcome == ("settled" if view_kind == "live" else "active")
    else:
        reply = finish_attempt(target, "att-vg", 210, 200, deps)
        if view_kind == "live":
            assert reply.outcome == "already_running" and reply.session_id == "bound-live"
        else:
            expected_reason = "binding_unclear" if view_kind == "blocked" else "bellhop_unavailable"
            assert reply.outcome == "deferred" and reply.reason == expected_reason
    assert not stops
    assert all(c[0] != "fail" for c in bh.calls)
    stored = start_record.load(target.state_dir, "demo")
    assert stored is not None
    if view_kind == "live":
        assert stored.state == "live" and stored.session_id == "bound-live"
    else:
        assert stored.state == "opening"


@pytest.mark.parametrize("end_case", ["status_failed_deadline", "attempt_expired"])
def test_mismatch_survives_deadline_status_failed_and_attempt_expired(
    tmp_path: Path, end_case: str
) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    start_record.save(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="att-mm-end",
            state="opening",
            source="wake",
            harness="claude",
            created_at=now,
            deadline=now + 10,
            updated_at=now,
            session_id="sess-mm",
            socket=str(target.runtime_dir / "claude-demo-att-mm-end.tmux"),
            tmux_server=Generation(200, now),
            starter=Generation(300, now),
        ),
    )
    complete_calls = [0]

    def complete_seq() -> BellhopReply:
        complete_calls[0] += 1
        if end_case == "attempt_expired" and complete_calls[0] >= 2:
            return BellhopReply(False, {}, "attempt_expired", "deadline passed")
        return BellhopReply(False, {}, "attempt_mismatch", "wrong session")

    status_reply = (
        BellhopReply(
            True,
            {
                "status": "ok",
                "attempt": {
                    "attempt_id": "att-mm-end",
                    "state": "failed",
                    "reason": "deadline passed",
                },
            },
        )
        if end_case == "status_failed_deadline"
        else BellhopReply(
            True, {"status": "ok", "attempt": {"attempt_id": "att-mm-end", "state": "starting"}}
        )
    )
    bh = FakeBellhop(status_reply=status_reply)
    bh.complete = lambda *_a: complete_seq()  # type: ignore[method-assign]
    stops: list[StartRecord] = []
    stop_times: list[float] = []
    deps = _deps(
        bh,
        clock,
        hls={"sessions": [{"session": {"id": "sess-mm"}, "process": {"pid": 211}}]},
        stop_result="stopped",
        stops=stops,
    )
    base_stop = deps.stop_terminal

    def timed_stop(tgt: StartTarget, rec: StartRecord, timeout: float) -> StopResult:
        stop_times.append(clock.wall())
        return base_stop(tgt, rec, timeout)

    deps = replace(deps, stop_terminal=timed_stop)
    res = finish_attempt(target, "att-mm-end", 210, 200, deps)
    assert res.outcome == "failed" and res.reason == "wrong_session"
    assert ("view", "demo") in bh.calls
    assert [r.attempt_id for r in stops] == ["att-mm-end"]
    assert len(stop_times) == 1 and stop_times[0] >= now + 10
    if end_case == "attempt_expired":
        assert complete_calls[0] >= 2


def test_view_guard_refuses_stop_before_deadline(tmp_path: Path) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    record = StartRecord(
        agent="demo",
        attempt_id="att-vg-early",
        state="opening",
        source="wake",
        harness="claude",
        created_at=now,
        deadline=now + 60,
        updated_at=now,
        session_id="sess-vg-early",
        socket=str(target.runtime_dir / "claude-demo-att-vg-early.tmux"),
        tmux_server=Generation(200, now),
        starter=Generation(300, now),
    )
    bh = FakeBellhop(view_result=Snapshot(None, frozenset()))
    stops: list[StartRecord] = []
    deps = _deps(bh, clock, stop_result="stopped", stops=stops)
    ctx = ps._finish_ctx(target, deps)
    guarded = ps._view_guard_before_stop(ctx, record, bellhop="failed", lock_save=True)
    assert guarded is not None
    saved, reply = guarded
    assert saved is None
    assert reply is not None
    assert reply.outcome == "deferred" and reply.reason == "start_in_progress"
    assert not stops


def test_start_permanent_wait_returns_started_with_session_id(tmp_path: Path) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    bh = FakeBellhop(view_result=Snapshot(None, frozenset()))
    hls = {"sessions": [{"session": {"id": "sess-wait"}, "process": {"pid": 211}}]}
    deps = _deps(bh, clock, hls=hls, attempt_id="att-wait", session_id="sess-wait")

    first = start_permanent(target, deps, source="manual", wait=True)
    assert first.outcome == "started"
    assert first.attempt_id == "att-wait"
    assert first.deadline == now + ps.DEFAULT_STARTUP_SECONDS
    assert first.session_id == "sess-wait"

    direct = first.to_json(now=(first.deadline or 0) + 5)
    assert direct["outcome"] == "started"
    assert direct["attempt_id"] == "att-wait"
    assert direct["session_id"] == "sess-wait"

    wake_payload = first.to_json(request_id="wk_wait", wake=True, now=now)
    assert wake_payload["outcome"] == "started"
    assert "session_id" not in wake_payload

    bh_live = FakeBellhop(view_result=Snapshot("sess-wait", frozenset()))
    second = start_permanent(target, _deps(bh_live, clock), source="manual", wait=True)
    assert second.outcome == "already_running"
    assert second.session_id == "sess-wait"


def test_sandbox_request_preserves_live_record_and_recovers_after_exit(tmp_path: Path) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    slot = Slot(Job("demo", "launch", Cron.parse("* * * * *")), now // 60)
    live = StartRecord(
        agent="demo",
        attempt_id="att-slot",
        state="live",
        source="clock",
        harness="claude",
        created_at=now - 60,
        deadline=now + 60,
        updated_at=now - 58,
        cause=f"schedule {slot.key}:0",
        session_id="live123",
    )
    start_record.save(target.state_dir, live)
    queued = start_permanent(
        target,
        _deps(FakeBellhop(), clock, sandboxed=True, attempt_id="sb-1"),
        wake_request=WakeRequest("demo", "wk_sb", now + 30),
    )
    assert queued.outcome == "deferred" and queued.reason == "sandboxed_queued"
    assert start_record.load(target.state_dir, "demo") == live
    assert start_record.load_request(target.state_dir, "demo") is not None

    # Session still running: clears request, preserves attempt/session/cause, classify == fired.
    bh_live = FakeBellhop(view_result=Snapshot("live123", frozenset({"live123"}), "start att-slot"))
    served = fulfill_requested(target, _deps(bh_live, clock))
    assert served is not None and served.outcome == "already_running"
    assert start_record.load_request(target.state_dir, "demo") is None
    after = start_record.load(target.state_dir, "demo")
    assert after == live
    resolved_cause = start_record.resolve_cause(
        target.state_dir, "demo", "start att-slot", session_id="live123"
    )
    assert (
        classify(
            slot,
            Intent("launch", None, attempt=0),
            Snapshot("live123", frozenset(), resolved_cause),
        ).status
        == "fired"
    )

    # After normal exit (record still says live, Bellhop view is empty), request starts fresh.
    start_permanent(
        target,
        _deps(FakeBellhop(), clock, sandboxed=True, attempt_id="sb-2"),
        wake_request=WakeRequest("demo", "wk_sb2", now + 30),
    )
    bh_gone = FakeBellhop(view_result=Snapshot(None, frozenset()))
    restarted = fulfill_requested(target, _deps(bh_gone, clock, attempt_id="att-fresh"))
    assert restarted is not None and restarted.outcome == "started"
    assert restarted.attempt_id == "att-fresh"
    assert start_record.load_request(target.state_dir, "demo") is None
    fresh = start_record.load(target.state_dir, "demo")
    assert fresh is not None and fresh.attempt_id == "att-fresh"


def test_fulfill_requested_preserves_request_when_tick_budget_too_small(tmp_path: Path) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    req = StartRecord(
        agent="demo",
        attempt_id="sb-7s",
        state="requested",
        source="wake",
        harness="claude",
        created_at=now - 10,
        deadline=now + 600,
        updated_at=now - 10,
        for_wake=True,
        sandboxed_request=True,
    )
    start_record.save_request(target.state_dir, req)
    bh = FakeBellhop()
    orig_view = bh.view

    def slow_view(agent: str, timeout: float) -> Snapshot | str:
        clock.now += 1.0
        clock.mono += 1.0
        return orig_view(agent, timeout)

    bh.view = slow_view  # type: ignore[method-assign]
    opened: list[tuple[str, ...]] = []
    reply = fulfill_requested(target, _deps(bh, clock, opened_argv=opened), budget_seconds=8.0)
    assert reply is not None and reply.outcome == "deferred" and reply.reason == "timeout"
    assert not opened
    assert all(c[0] != "announce" for c in bh.calls)
    kept = start_record.load_request(target.state_dir, "demo")
    assert kept is not None and kept.attempt_id == "sb-7s"
    assert start_record.load(target.state_dir, "demo") is None


def test_fulfill_defers_on_active_start_and_keeps_request_on_unreachable_announce(
    tmp_path: Path,
) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    start_record.save(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="att-active",
            state="opening",
            source="manual",
            harness="claude",
            created_at=now,
            deadline=now + 120,
            updated_at=now,
            session_id="sess-a",
            starter=Generation(100, now),
        ),
    )
    start_record.save_request(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="sb-wait",
            state="requested",
            source="wake",
            harness="claude",
            created_at=now - 5,
            deadline=now + 600,
            updated_at=now - 5,
            for_wake=True,
            sandboxed_request=True,
        ),
    )
    active = fulfill_requested(target, _deps(FakeBellhop(), clock))
    assert active is not None
    assert active.outcome == "deferred" and active.reason == "start_in_progress"
    assert start_record.load_request(target.state_dir, "demo") is not None

    # Legacy requested+sandboxed_request record in starts/<agent>.json settles cleanly (never started).
    start_record.save(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="legacy-sb",
            state="requested",
            source="wake",
            harness="claude",
            created_at=now,
            deadline=now + 600,
            updated_at=now,
            for_wake=True,
            sandboxed_request=True,
        ),
    )
    bh_down = FakeBellhop(
        announce_reply=BellhopReply(False, {}, "bellhop_unavailable", "down", unreachable=True)
    )
    legacy = fulfill_requested(target, _deps(bh_down, clock, attempt_id="after-legacy"))
    assert legacy is not None and legacy.outcome == "deferred"
    assert legacy.reason == "bellhop_unavailable"
    # Request survives when announce was unreachable.
    kept = start_record.load_request(target.state_dir, "demo")
    assert kept is not None and kept.attempt_id == "sb-wait"


def test_competing_manual_wait_retires_prior_sandbox_request(tmp_path: Path) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    start_permanent(
        target,
        _deps(FakeBellhop(), clock, sandboxed=True, attempt_id="sb-before"),
        wake_request=WakeRequest("demo", "wk_sb", now + 30),
    )
    assert start_record.load_request(target.state_dir, "demo") is not None

    clock.sleep(1.0)
    hls = {"sessions": [{"session": {"id": "sess-m"}, "process": {"pid": 211}}]}
    manual = start_permanent(
        target,
        _deps(FakeBellhop(), clock, attempt_id="att-m", session_id="sess-m", hls=hls),
        source="manual",
        wait=True,
    )
    assert manual.outcome == "started" and manual.session_id == "sess-m"
    assert start_record.load_request(target.state_dir, "demo") is None

    clock.sleep(30.0)
    opened: list[tuple[str, ...]] = []
    after = fulfill_requested(
        target,
        _deps(FakeBellhop(view_result=Snapshot(None, frozenset())), clock, opened_argv=opened),
    )
    assert after is None
    assert not opened


def test_competing_start_already_running_retires_sandbox_request(tmp_path: Path) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    start_permanent(
        target,
        _deps(FakeBellhop(), clock, sandboxed=True, attempt_id="sb-live"),
        wake_request=WakeRequest("demo", "wk_live", now + 30),
    )
    assert start_record.load_request(target.state_dir, "demo") is not None

    reply = start_permanent(
        target,
        _deps(FakeBellhop(view_result=Snapshot("sess-live", frozenset())), clock),
        source="manual",
    )
    assert reply.outcome == "already_running" and reply.session_id == "sess-live"
    assert start_record.load_request(target.state_dir, "demo") is None

    clock.sleep(30.0)
    opened: list[tuple[str, ...]] = []
    after = fulfill_requested(
        target,
        _deps(FakeBellhop(view_result=Snapshot(None, frozenset())), clock, opened_argv=opened),
    )
    assert after is None
    assert not opened


def test_competing_manual_without_wait_retires_sandbox_request(tmp_path: Path) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    start_permanent(
        target,
        _deps(FakeBellhop(), clock, sandboxed=True, attempt_id="sb-nowait"),
        wake_request=WakeRequest("demo", "wk_nw", now + 30),
    )
    started = start_permanent(
        target,
        _deps(FakeBellhop(), clock, attempt_id="att-nw", session_id="sess-nw"),
        source="manual",
    )
    assert started.outcome == "started"
    assert start_record.load_request(target.state_dir, "demo") is None


def test_competing_manual_wait_preserves_request_replaced_during_finish(tmp_path: Path) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    start_permanent(
        target,
        _deps(FakeBellhop(), clock, sandboxed=True, attempt_id="sb-old"),
        wake_request=WakeRequest("demo", "wk_old", now + 30),
    )
    base = _deps(FakeBellhop(), clock, attempt_id="att-race", session_id="sess-race")
    replaced = False

    def hls_replacing(_timeout: float) -> Mapping[str, object]:
        nonlocal replaced
        if not replaced:
            replaced = True
            start_record.save_request(
                target.state_dir,
                StartRecord(
                    agent="demo",
                    attempt_id="sb-new",
                    state="requested",
                    source="wake",
                    harness="claude",
                    created_at=now + 5,
                    deadline=now + 600,
                    updated_at=now + 5,
                    for_wake=True,
                    sandboxed_request=True,
                ),
            )
        return {"sessions": [{"session": {"id": "sess-race"}, "process": {"pid": 211}}]}

    manual = start_permanent(
        target, replace(base, hls_sessions=hls_replacing), source="manual", wait=True
    )
    assert manual.outcome == "started" and manual.session_id == "sess-race"
    kept = start_record.load_request(target.state_dir, "demo")
    assert kept is not None and kept.attempt_id == "sb-new"

    opened: list[tuple[str, ...]] = []
    restarted = fulfill_requested(
        target,
        _deps(
            FakeBellhop(view_result=Snapshot(None, frozenset())),
            clock,
            attempt_id="att-after",
            opened_argv=opened,
        ),
    )
    assert restarted is not None and restarted.outcome == "started"
    assert len(opened) == 1
    assert start_record.load_request(target.state_dir, "demo") is None


def test_fulfill_requested_retires_request_when_settlement_finds_live(tmp_path: Path) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    start_record.save(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="att-old",
            state="opening",
            source="manual",
            harness="claude",
            created_at=now - 200,
            deadline=now - 10,
            updated_at=now - 200,
            session_id="sess-live",
            starter=Generation(100, now - 200),
        ),
    )
    start_record.save_request(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="sb-settle",
            state="requested",
            source="wake",
            harness="claude",
            created_at=now - 5,
            deadline=now + 600,
            updated_at=now - 5,
            for_wake=True,
            sandboxed_request=True,
        ),
    )
    bh = FakeBellhop(
        view_result=Snapshot("sess-live", frozenset({"sess-live"})),
        status_reply=BellhopReply(
            True,
            {
                "attempt": {
                    "attempt_id": "att-old",
                    "state": "live",
                    "session_id": "sess-live",
                }
            },
        ),
    )
    reply = fulfill_requested(target, _deps(bh, clock))
    assert reply is not None and reply.outcome == "already_running"
    assert reply.session_id == "sess-live"
    assert start_record.load_request(target.state_dir, "demo") is None


def test_fulfill_requested_keeps_request_when_spawn_finisher_times_out_then_retries(
    tmp_path: Path,
) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    start_permanent(
        target,
        _deps(FakeBellhop(), clock, sandboxed=True, attempt_id="sb-fin"),
        wake_request=WakeRequest("demo", "wk_fin", now + 30),
    )
    stops: list[StartRecord] = []
    base = _deps(
        FakeBellhop(view_result=Snapshot(None, frozenset())),
        clock,
        attempt_id="att-fail",
        stops=stops,
    )

    def timeout_finisher(
        _t: StartTarget, _r: StartRecord, _h: OwnedHandle, _to: float
    ) -> Generation | None:
        raise TimeoutError("finisher timed out")

    first = fulfill_requested(target, replace(base, spawn_finisher=timeout_finisher))
    assert first is not None and first.outcome == "deferred" and first.reason == "timeout"
    assert len(stops) == 1
    failed = start_record.load(target.state_dir, "demo")
    assert failed is not None and failed.state == "failed" and failed.reason == "timeout"
    kept = start_record.load_request(target.state_dir, "demo")
    assert kept is not None and kept.attempt_id == "sb-fin"

    clock.sleep(30.0)
    second = fulfill_requested(
        target,
        _deps(
            FakeBellhop(view_result=Snapshot(None, frozenset())),
            clock,
            attempt_id="att-retry",
        ),
    )
    assert second is not None and second.outcome == "started" and second.attempt_id == "att-retry"
    assert start_record.load_request(target.state_dir, "demo") is None


def test_competing_start_consumes_request_left_after_finisher_timeout(tmp_path: Path) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    start_permanent(
        target,
        _deps(FakeBellhop(), clock, sandboxed=True, attempt_id="sb-comp"),
        wake_request=WakeRequest("demo", "wk_comp", now + 30),
    )
    base = _deps(
        FakeBellhop(view_result=Snapshot(None, frozenset())),
        clock,
        attempt_id="att-timeout",
    )

    def timeout_finisher(
        _t: StartTarget, _r: StartRecord, _h: OwnedHandle, _to: float
    ) -> Generation | None:
        raise TimeoutError("finisher timed out")

    deferred = fulfill_requested(target, replace(base, spawn_finisher=timeout_finisher))
    assert deferred is not None and deferred.outcome == "deferred" and deferred.reason == "timeout"
    assert start_record.load_request(target.state_dir, "demo") is not None

    hls = {"sessions": [{"session": {"id": "sess-c"}, "process": {"pid": 211}}]}
    manual = start_permanent(
        target,
        _deps(FakeBellhop(), clock, attempt_id="att-c", session_id="sess-c", hls=hls),
        source="manual",
        wait=True,
    )
    assert manual.outcome == "started" and manual.session_id == "sess-c"
    assert start_record.load_request(target.state_dir, "demo") is None


@pytest.mark.parametrize("live_offset", [0, 1], ids=["same_second", "newer"])
def test_fulfill_requested_retires_request_when_live_record_not_older(
    tmp_path: Path, live_offset: int
) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    start_record.save_request(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="sb-net",
            state="requested",
            source="wake",
            harness="claude",
            created_at=now,
            deadline=now + 600,
            updated_at=now,
            for_wake=True,
            sandboxed_request=True,
        ),
    )
    start_record.save(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="att-broke-before-unlink",
            state="live",
            source="manual",
            harness="claude",
            created_at=now + live_offset,
            deadline=now + 120,
            updated_at=now + live_offset,
            session_id="sess-done",
        ),
    )
    opened: list[tuple[str, ...]] = []
    reply = fulfill_requested(
        target,
        _deps(
            FakeBellhop(view_result=Snapshot(None, frozenset())),
            clock,
            attempt_id="att-should-not-run",
            opened_argv=opened,
        ),
    )
    assert reply is None
    assert not opened
    assert start_record.load_request(target.state_dir, "demo") is None


def test_fulfill_requested_starts_when_older_live_record_exited(tmp_path: Path) -> None:
    target = _target(tmp_path)
    clock = Clock()
    now = int(clock.wall())
    start_record.save(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="att-old-exit",
            state="live",
            source="manual",
            harness="claude",
            created_at=now - 1,
            deadline=now + 120,
            updated_at=now - 1,
            session_id="sess-old",
        ),
    )
    start_record.save_request(
        target.state_dir,
        StartRecord(
            agent="demo",
            attempt_id="sb-after-exit",
            state="requested",
            source="wake",
            harness="claude",
            created_at=now,
            deadline=now + 600,
            updated_at=now,
            for_wake=True,
            sandboxed_request=True,
        ),
    )
    opened: list[tuple[str, ...]] = []
    reply = fulfill_requested(
        target,
        _deps(
            FakeBellhop(view_result=Snapshot(None, frozenset())),
            clock,
            attempt_id="att-fresh-after-exit",
            opened_argv=opened,
        ),
    )
    assert reply is not None and reply.outcome == "started"
    assert reply.attempt_id == "att-fresh-after-exit"
    assert len(opened) == 1
    assert start_record.load_request(target.state_dir, "demo") is None
