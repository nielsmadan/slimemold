import json
import os
import sys
import time
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from fixtures.provider_fixture import record, waits
from fixtures.rules_fixture import install_list
from slimemold.adapters.codex import codex_exit
from slimemold.cli import main
from slimemold.commands.common import ClockPaths
from slimemold.config import service_policy
from slimemold.diagnostics.alerts import lock
from slimemold.runtime.store import NAME, named_since, record_observation
from slimemold.scheduler import dm_recovery
from slimemold.scheduler.clock_io import JSON, Services
from slimemold.scheduler.journal import Intent, tick_lock

NUDGE = ["nudge", "--as-clock", "--apply"]
FIRST = "cb_000000000001"
SECOND = "cb_000000000002"
SPORE = "spore-0123456789abcdef0123456789abcdef"
SNIPPET = "synthetic private text"
TOOL = """
import json
import sys
from pathlib import Path

root = Path(__file__).parent
trace = root / "trace"
argv = sys.argv[1:]
assert argv[-1] == "--json", argv
name = Path(sys.argv[0]).name
if name == "callboard":
    assert argv[:2] == ["--as", "slimemold-clock"], argv
    if argv[2:4] == ["admin", "recovery-candidates"]:
        assert argv[4] == "--limit" and int(argv[5]) > 0, argv
        assert len(argv) == 7 or (len(argv) == 9 and argv[6] == "--cursor"), argv
        step = "candidates:" + (argv[7] if "--cursor" in argv else "first")
    elif argv[2] == "who":
        assert len(argv) == 4, argv
        step = "who"
    else:
        assert argv[2] == "dm", argv
        step = "nudge"
elif name == "bellhop":
    step = argv[0]
    if step == "send":
        assert argv[3:5] == ["--wake", "--key"] and argv[6:8] == ["--from", "slimemold-clock"], argv
    elif step == "agents":
        assert argv[1:-1] == [], argv
    elif step == "sessions":
        assert argv[1:-1] in (["--read-only", "--no-probe"], []), argv
    else:
        raise AssertionError(argv)
else:
    assert name == "digest" and argv[0] == "send", argv
    (root / "digest-message").write_text(sys.stdin.read())
    step = "digest"

previous = [json.loads(line) for line in trace.read_text().splitlines()] if trace.exists() else []
with trace.open("a") as out:
    print(json.dumps([step, argv]), file=out)
count = sum(item[0] == step for item in previous)
replies = json.loads((root / "replies").read_text())[step]
reply = replies[min(count, len(replies) - 1)]
if "write" in reply:
    path, content = reply["write"]
    Path(path).write_text(content)
if step == "digest":
    print(json.dumps(reply or {"ok": True}))
    sys.exit(0 if not reply else 1)
if step == "send" and reply.get("reply") == "success":
    reply = {"message": {"key": argv[5], "state": "pending", "route": "launch",
                         "target": {"kind": "agent", "agent": argv[1]}}}
if "raw" in reply:
    print(reply["raw"])
else:
    print(json.dumps({"schema_version": 1, "status": "ok", "warnings": [], **reply}))
sys.exit(reply.get("exit", 0))
"""


def row(id: str = FIRST, *, recipient: str = "alder", age: int = 5, away: bool = False) -> JSON:
    return {
        "id": id,
        "recipient": recipient,
        "sender": "birch",
        "created_at": (datetime.now(UTC) - timedelta(seconds=age)).isoformat(),
        "away": away,
    }


def page(*messages: JSON, cursor: str | None = None, skipped: list[JSON] | None = None) -> JSON:
    return {
        "candidates": list(messages),
        "next_cursor": cursor,
        "incomplete": cursor is not None or bool(skipped),
        "skipped": skipped or [],
    }


def participant(route: str = "alder", *, kind: str = "agent", away: object = None) -> JSON:
    return {"handle": "alder", "kind": kind, "route": route, "away": away}


def roster(*people: JSON) -> JSON:
    return {"you": "slimemold-clock", "you_from": "--as", "participants": list(people)}


def agent(
    name: str = "alder",
    *,
    binding: JSON | None = None,
    harness: str = "pi",
    configured: bool = True,
) -> JSON:
    return {"agent": name, "harness": harness, "configured": configured, "binding": binding}


def binding(state: str, detail: str = "") -> JSON:
    return {"state": state, "session_id": "dead00", "detail": detail, "cause": "synthetic"}


@dataclass
class Clock:
    home: Path
    tools: Path
    replies: dict[str, list[JSON]] = field(default_factory=dict)

    @property
    def config(self) -> Path:
        return self.home / ".config/slimemold"

    @property
    def state(self) -> Path:
        return self.home / ".local/state/slimemold/clock"

    @property
    def ledger(self) -> Path:
        return self.state / dm_recovery.LEDGER

    def steps(self, step: str) -> list[list[str]]:
        path = self.tools / "trace"
        if not path.exists():
            return []
        return [argv for key, argv in map(json.loads, path.read_text().splitlines()) if key == step]

    def sync(self, recipients: str = '["alder"]', *, nudge: bool = False) -> str:
        return (
            f"clock_recipients = {recipients}\n"
            'agents_dir = "agents"\nprompt_dir = "prompts"\nwrapper_dir = "wrap"\n'
            'bellhop_config = "../bellhop/config.toml"\ndefault_cwd = "work"\n'
            'schedule_file = "schedule.jsonl"\n[homes]\n'
            + ('[nudge]\nmembers = ["alder"]\n' if nudge else "")
        )

    def configure(self, recipients: str = '["alder"]', *, nudge: bool = False) -> None:
        (self.config / "config.toml").write_text(self.sync(recipients, nudge=nudge))

    def run(self, args: list[str] | None = None) -> int:
        (self.tools / "replies").write_text(json.dumps(self.replies))
        return main(NUDGE if args is None else args)

    def events(self) -> list[JSON]:
        return [
            dict(record.entry.body)
            for record in named_since(self.state / NAME, dm_recovery.EVENT, 0).records
        ]

    def wake_keys(self) -> list[str]:
        return [argv[5] for argv in self.steps("send")]


@pytest.fixture
def clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Clock:
    c = Clock(tmp_path / "home", tmp_path / "fake")
    c.tools.mkdir()
    c.config.mkdir(parents=True)
    c.configure()
    (c.config / "schedule.jsonl").write_text("")
    for tool in ("callboard", "bellhop", "digest"):
        script = c.tools / tool
        script.write_text(f"#!{sys.executable}\n" + TOOL)
        script.chmod(0o700)
    c.replies = {
        "candidates:first": [page(row())],
        "who": [roster(participant())],
        "agents": [{"agents": [agent()]}],
        "sessions": [{"sessions": []}],
        "send": [{"reply": "success"}],
        "digest": [{}],
    }
    marker = tmp_path / "paused"
    policy = tmp_path / "recipients"
    policy.write_text("alder cedar " + SPORE)
    monkeypatch.setattr(service_policy, "service_home", lambda: c.home)
    monkeypatch.setattr(
        service_policy,
        "installed_policy",
        lambda: service_policy.ClockPolicy(frozenset(policy.read_text().split()), marker),
    )
    monkeypatch.setattr(
        service_policy, "marker_directory", lambda path: (path.parent, directory_fd(path))
    )

    def trusted(directory: Path, *_: object) -> None:
        assert directory == tmp_path

    monkeypatch.setattr(service_policy, "require_protected_directory", trusted)

    def paths(p: ClockPaths) -> ClockPaths:
        return replace(
            p,
            env={"HOME": str(c.home), "PATH": str(c.tools)},
            alert_command=str(c.tools / "digest"),
        )

    monkeypatch.setattr("slimemold.commands.common.service_paths", paths)
    return c


def directory_fd(path: Path) -> int:
    return os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)


def key(id: str = FIRST) -> str:
    return f"slimemold-dm-recovery-{id}"


def statuses(clock: Clock) -> list[object]:
    return [event["status"] for event in clock.events()]


def test_wakes_once_with_only_a_pointer_and_keeps_recovery_independent_of_idle_nudge(
    clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    clock.replies["candidates:first"] = [page({**row(), "body": SNIPPET})]
    assert clock.run() == clock.run() == 0
    assert clock.steps("send") == [
        [
            "send",
            "alder",
            f"Unreached direct message {FIRST}; read it with: callboard read {FIRST}",
            "--wake",
            "--key",
            key(),
            "--from",
            "slimemold-clock",
            "--json",
        ]
    ]
    assert statuses(clock) == ["wake accepted"]
    assert {json.loads(line)["status"] for line in capsys.readouterr().out.splitlines()} == {
        "wake accepted",
        "disabled",
    }


def test_one_wake_for_all_messages_then_a_new_message_gets_its_own_key(clock: Clock) -> None:
    third = "cb_000000000003"
    clock.replies["candidates:first"] = [
        page(row(age=10), row(SECOND)),
        page(row(age=10), row(SECOND)),
    ]
    assert clock.run() == 0
    assert clock.events()[0]["messages"] == [FIRST, SECOND]
    assert "Check callboard inbox" in clock.steps("send")[0][2]
    assert set(dm_recovery.load(clock.ledger)) == {FIRST, SECOND}
    assert clock.run() == 0
    clock.replies["candidates:first"].append(page(row(third)))
    assert clock.run() == 0
    assert clock.wake_keys() == [key(), key(third)]


@pytest.mark.parametrize("reason", ["empty", "too-old", "future", "away", "not-allowed", "spore"])
def test_only_callboards_recent_eligible_direct_messages_can_wake(
    clock: Clock, reason: str
) -> None:
    if reason == "empty":
        clock.replies["candidates:first"] = [page()]
    elif reason == "too-old":
        clock.replies["candidates:first"] = [page(row(age=86401))]
    elif reason == "future":
        clock.replies["candidates:first"] = [page(row(age=-60))]
    elif reason == "away":
        clock.replies["candidates:first"] = [page(row(away=True))]
    elif reason == "not-allowed":
        clock.replies["candidates:first"] = [page(row(recipient="cedar"))]
        clock.replies["agents"] = [{"agents": [agent("cedar")]}]
    else:
        clock.configure(json.dumps(["alder", SPORE]))
        clock.replies["candidates:first"] = [page(row(recipient=SPORE))]
        clock.replies["agents"] = [{"agents": [agent(SPORE)]}]
        clock.replies["who"] = [roster({**participant(SPORE), "handle": SPORE})]
    assert clock.run() == 0
    assert clock.wake_keys() == []
    assert not clock.ledger.exists()


@pytest.mark.parametrize(
    ("listed", "sessions", "expected"),
    [
        (
            agent(binding=binding("live")),
            [{"agent": "alder", "session_id": "dead00", "reachable": True}],
            "not stopped",
        ),
        (agent(binding=binding("live")), [], "not stopped"),
        (agent(binding=binding("starting")), [], "not stopped"),
        (
            agent(
                binding=binding(
                    "failed", "start failed: the agent's tmux pane closed before it was ready"
                )
            ),
            [],
            "not stopped",
        ),
        (agent(binding=binding("unknown")), [], "not stopped"),
        (agent(configured=False), [], "not stopped"),
        (agent(), [{"agent": "alder", "session_id": "dead00"}], "not stopped"),
        (agent(binding=binding("failed", "process exited")), [], "wake accepted"),
    ],
    ids=[
        "running",
        "unresolved",
        "starting",
        "failed",
        "unknown",
        "unconfigured",
        "unbound-but-listed",
        "exited",
    ],
)
def test_binding_must_establish_stopped(
    clock: Clock, listed: JSON, sessions: list[JSON], expected: str
) -> None:
    clock.replies["agents"] = [{"agents": [listed]}]
    clock.replies["sessions"] = [{"sessions": sessions}]
    assert clock.run() == 0
    assert statuses(clock) == [expected]
    assert clock.wake_keys() == ([key()] if expected == "wake accepted" else [])


@pytest.mark.parametrize("harness", ["antigravity", "claude", "pi"])
def test_an_exited_agent_is_woken_on_every_harness(clock: Clock, harness: str) -> None:
    listed = agent(binding=binding("failed", "process exited"), harness=harness)
    clock.replies["agents"] = [{"agents": [listed]}]
    assert clock.run() == 0
    assert clock.wake_keys() == [key()]


@pytest.mark.parametrize("fault", ["unknown-harness", "no-binding", "listed-twice"])
def test_an_agent_with_an_unrecognized_record_does_not_hold_up_the_next_one(
    clock: Clock, fault: str
) -> None:
    clock.configure('["alder", "cedar"]')
    records = {
        "unknown-harness": [agent(harness="synthetic")],
        "no-binding": [{k: v for k, v in agent().items() if k != "binding"}],
        "listed-twice": [agent(), agent()],
    }[fault]
    clock.replies["candidates:first"] = [page(row(age=10), row(SECOND, recipient="cedar"))]
    clock.replies["who"] = [roster(participant(), {**participant("cedar"), "handle": "cedar"})]
    clock.replies["agents"] = [{"agents": [*records, agent("cedar")]}]
    assert clock.run() == 0
    assert [(e["target"], e["status"]) for e in clock.events()] == [
        ("alder", "held"),
        ("cedar", "wake accepted"),
    ]
    assert clock.wake_keys() == [key(SECOND)]


@pytest.mark.parametrize("gone", [False, True])
def test_a_codex_exit_requires_positive_proof_the_server_and_pane_are_gone(
    clock: Clock, monkeypatch: pytest.MonkeyPatch, gone: bool
) -> None:
    clock.replies["agents"] = [
        {"agents": [agent(binding=binding("failed", "thread no longer listed"), harness="codex")]}
    ]
    monkeypatch.setattr(codex_exit, "recorded", lambda *_: (15, "synthetic-pane", None, None))
    monkeypatch.setattr(codex_exit, "pid_gone", lambda pid: gone and pid == 15)
    monkeypatch.setattr(codex_exit, "pane_root", lambda *_: None)
    assert clock.run() == 0
    assert (statuses(clock), clock.wake_keys()) == (
        (["wake accepted"], [key()]) if gone else (["not stopped"], [])
    )


@pytest.mark.parametrize(
    "change", ["read", "away", "running", "pause", "sync-allow", "admin-allow", "restart"]
)
def test_pre_wake_checks_current_evidence_not_the_initial_candidate_page(
    clock: Clock, change: str
) -> None:
    if change == "read":
        clock.replies["candidates:first"].append(page())
    elif change == "away":
        clock.replies["candidates:first"].append(page(row(away=True)))
    elif change == "running":
        clock.replies["sessions"] = [{"sessions": [{"agent": "alder", "session_id": "live00"}]}]
    else:
        paths = {
            "pause": (clock.home.parent / "paused", ""),
            "sync-allow": (clock.config / "config.toml", clock.sync('["cedar"]')),
            "admin-allow": (clock.home.parent / "recipients", "cedar"),
            "restart": (
                clock.config / "schedule.jsonl",
                '{"agent":"alder","action":"restart","cron":"* * * * *"}\n',
            ),
        }
        path, text = paths[change]
        clock.replies["sessions"] = [{"sessions": [], "write": [str(path), text]}]
    assert clock.run() == 0
    assert clock.wake_keys() == []
    assert not clock.ledger.exists()
    assert len(clock.steps("candidates:first")) == (1 if change == "running" else 2)
    if change in {"pause", "sync-allow", "admin-allow", "restart"}:
        assert statuses(clock) == ["held"]


@pytest.mark.parametrize("late", [False, True])
def test_refuses_a_different_bellhop_instance(clock: Clock, late: bool) -> None:
    config = clock.config / "config.toml"
    mismatch = clock.sync().replace("../bellhop/config.toml", "../other/config.toml")
    if late:
        clock.replies["sessions"] = [{"sessions": [], "write": [str(config), mismatch]}]
    else:
        config.write_text(mismatch)
    assert clock.run() == 0
    assert statuses(clock) == ["skipped"]
    assert clock.wake_keys() == []
    assert not clock.ledger.exists()


def test_pending_restart_without_a_schedule_row_holds_the_attempt(clock: Clock) -> None:
    pending = clock.state / "pending" / "alder__20261201-1100.json"
    pending.parent.mkdir(parents=True)
    pending.write_text(Intent("restart", "dead00").encode())
    assert clock.run() == 0
    assert clock.events()[0]["reason"] == "pending-restart"
    assert not clock.ledger.exists()
    pending.unlink()
    assert clock.run() == 0
    assert clock.wake_keys() == [key()]


def test_a_fifo_schedule_does_not_block_the_digest(clock: Clock) -> None:
    schedule = clock.config / "schedule.jsonl"
    schedule.unlink()
    os.mkfifo(schedule)
    (clock.config / "digest.toml").write_text('room = "reports"\nat = "00:00"')
    assert clock.run() == 0
    assert clock.events()[0]["reason"] == "recovery send gate unavailable"
    assert len(clock.steps("digest")) == 1
    assert clock.wake_keys() == []


@pytest.mark.parametrize("cause", ["pause", "deadline"])
def test_a_late_pause_or_exhausted_budget_releases_an_unsent_reservation(
    clock: Clock, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    marker = clock.home.parent / "paused"
    elapsed = 0.0
    save = dm_recovery.save

    def after_write(path: Path, attempts: dict[str, int]) -> None:
        nonlocal elapsed
        save(path, attempts)
        if attempts:
            if cause == "pause":
                marker.touch()
            else:
                elapsed = dm_recovery.ROUND_SECONDS

    with monkeypatch.context() as patch:
        patch.setattr(dm_recovery, "save", after_write)
        patch.setattr(
            dm_recovery, "time", SimpleNamespace(monotonic=lambda: elapsed, time=time.time)
        )
        assert clock.run() == 0
    assert dm_recovery.load(clock.ledger) == {}
    assert clock.wake_keys() == []
    assert statuses(clock) == (["held"] if cause == "pause" else ["skipped"])
    marker.unlink(missing_ok=True)
    assert clock.run() == 0
    assert clock.wake_keys() == [key()]


@pytest.mark.parametrize(
    "state", ["session", "other-agent", "missing", "human", "away", "changed", "unreadable"]
)
def test_only_a_current_matching_callboard_agent_route_allows_wake(
    clock: Clock, state: str
) -> None:
    allowed = roster(participant())
    gone = {
        "session": roster(participant("abcdef01")),
        "other-agent": roster(participant("birch")),
        "missing": roster(),
        "human": roster(participant(kind="human")),
        "away": roster(participant(away={"ends_at": "2099-01-01T00:00:00Z"})),
        "changed": roster(participant("birch")),
        "unreadable": {"raw": ""},
    }[state]
    clock.replies["who"] = [allowed, gone] if state in ("changed", "unreadable", "away") else [gone]
    assert clock.run() == 0
    assert statuses(clock) == (["skipped"] if state == "unreadable" else ["held"])
    assert clock.wake_keys() == []
    assert not clock.ledger.exists()


def test_a_failed_directory_sync_after_replacement_releases_the_unsent_ids(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    save = dm_recovery.save

    def write_then_fail(path: Path, attempts: dict[str, int]) -> None:
        save(path, attempts)
        if attempts:
            raise OSError("synthetic directory sync failure")

    with monkeypatch.context() as patch:
        patch.setattr(dm_recovery, "save", write_then_fail)
        assert clock.run() == 0
    assert statuses(clock) == ["skipped"]
    assert dm_recovery.load(clock.ledger) == {}
    assert clock.wake_keys() == []
    assert clock.run() == 0
    assert clock.wake_keys() == [key()]


def test_a_message_to_an_agent_that_waits_for_its_provider_wakes_it_once_it_is_back(
    clock: Clock,
) -> None:
    waits(clock.config, "alder")
    assert clock.run() == 0
    assert clock.wake_keys() == []
    assert clock.events() == []
    assert not clock.ledger.exists()
    record(clock.config)
    assert clock.run() == 0
    assert clock.wake_keys() == [key()]


def test_a_message_held_for_the_restart_window_stays_eligible(clock: Clock) -> None:
    schedule = clock.config / "schedule.jsonl"
    schedule.write_text('{"agent":"alder","action":"restart","cron":"* * * * *"}\n')
    assert clock.run() == 0
    assert statuses(clock) == ["held"]
    schedule.write_text("")
    assert clock.run() == 0
    assert clock.wake_keys() == [key()]


def test_a_concurrent_recovery_leaves_the_attempt_to_the_lock_holder(clock: Clock) -> None:
    clock.state.mkdir(parents=True)
    with lock(clock.state / "dm-recovery.lock"):
        assert clock.run() == 0
        assert clock.steps("candidates:first") == []
    assert clock.run() == 0
    assert clock.wake_keys() == [key()]


def test_recovery_leaves_an_eligible_wake_for_after_the_tick_lock_is_released(clock: Clock) -> None:
    with tick_lock(clock.state):
        assert clock.run() == 0
        assert clock.wake_keys() == []
        assert not clock.ledger.exists()
        assert len(clock.steps("candidates:first")) == 1
    assert clock.run() == 0
    assert clock.wake_keys() == [key()]


def test_service_preview_does_not_read_candidates_or_wake(clock: Clock) -> None:
    clock.state.mkdir(parents=True)
    assert clock.run(["nudge", "--as-clock"]) == 0
    assert clock.wake_keys() == []
    assert clock.steps("candidates:first") == []
    assert not clock.ledger.exists()


def test_paused_clock_and_interactive_preview_do_not_read_candidates(clock: Clock) -> None:
    (clock.home.parent / "paused").touch()
    assert (
        clock.run()
        == clock.run(
            [
                "nudge",
                "--config",
                str(clock.config / "config.toml"),
                "--state-dir",
                str(clock.state),
            ]
        )
        == 0
    )
    assert clock.steps("candidates:first") == []
    assert clock.wake_keys() == []


@pytest.mark.parametrize(
    "source",
    [
        "missing",
        "failing",
        "cut-off",
        "later-page",
        "recheck",
        "inventory",
        "warnings",
        "damaged",
        "fifo",
    ],
)
def test_unreadable_source_wakes_nobody_but_idle_nudge_and_digest_continue(
    clock: Clock, source: str
) -> None:
    clock.configure(nudge=True)
    (clock.config / "digest.toml").write_text('room = "reports"\nat = "00:00"')
    if source == "missing":
        (clock.tools / "callboard").unlink()
    elif source == "failing":
        clock.replies["candidates:first"] = [{"status": "error", "exit": 2}]
    elif source == "cut-off":
        clock.replies["candidates:first"] = [{"raw": '{"candidates": ['}]
    elif source == "later-page":
        clock.replies["candidates:first"] = [page(row(), cursor="next")]
        clock.replies["candidates:next"] = [{"raw": ""}]
    elif source == "recheck":
        clock.replies["candidates:first"].append({"raw": ""})
    elif source == "inventory":
        clock.replies["agents"] = [{"raw": ""}]
    elif source == "warnings":
        clock.replies["agents"] = [{"agents": [agent()], "warnings": ["incomplete inventory"]}]
    else:
        clock.state.mkdir(parents=True)
        if source == "fifo":
            os.mkfifo(clock.ledger)
        else:
            clock.ledger.write_text('{"broken":')
    assert clock.run() == 0
    assert statuses(clock) == ["skipped"]
    assert clock.wake_keys() == []
    assert len(clock.steps("digest")) == 1
    assert ["sessions", "--json"] in clock.steps("sessions")
    if source == "damaged":
        assert clock.ledger.read_text() == '{"broken":'


def test_follows_pages_past_attempted_messages_and_rechecks_later_pages(clock: Clock) -> None:
    old = [
        row(f"cb_{number:012x}", age=180 - number)
        for number in range(10, 10 + dm_recovery.PAGE_SIZE)
    ]
    clock.state.mkdir(parents=True)
    dm_recovery.save(clock.ledger, {str(item["id"]): int(time.time()) for item in old})
    clock.replies["candidates:first"] = [page(*old, cursor="next")]
    clock.replies["candidates:next"] = [
        page(row(), skipped=[{"id": SECOND, "recipient": "alder", "reason": "unknown"}])
    ]
    assert clock.run() == 0
    assert len(clock.steps("candidates:next")) == 2
    assert clock.wake_keys() == [key()]
    assert [
        (e["skipped"], e["incomplete"]) for e in clock.events() if e["status"] == "candidate scan"
    ] == [(1, True), (1, True)]


def test_page_cap_logs_a_prefix_and_does_not_read_an_extra_page(clock: Clock) -> None:
    clock.replies["candidates:first"] = [page(row(), cursor="2")]
    for count in range(2, 1 + dm_recovery.PAGES):
        clock.replies[f"candidates:{count}"] = [page(cursor=str(count + 1))]
    assert clock.run() == 0
    assert clock.wake_keys() == [key()]
    assert [e["page_limit"] for e in clock.events() if e["status"] == "candidate scan"] == [True]
    assert clock.steps(f"candidates:{dm_recovery.PAGES + 1}") == []


def test_does_not_begin_a_wake_without_a_full_wake_budget(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    elapsed = 0.0
    call = Services.call

    def slow(self: Services, *args: str, timeout: float = 12) -> JSON:
        nonlocal elapsed
        response = call(self, *args, timeout=timeout)
        if args[:2] == ("bellhop", "sessions"):
            elapsed = dm_recovery.ROUND_SECONDS - dm_recovery.WAKE_SECONDS + 0.25
        return response

    monkeypatch.setattr(Services, "call", slow)
    monkeypatch.setattr(
        dm_recovery, "time", SimpleNamespace(monotonic=lambda: elapsed, time=time.time)
    )
    assert clock.run() == 0
    assert statuses(clock) == ["skipped"]
    assert clock.wake_keys() == []
    assert not clock.ledger.exists()


def test_crash_after_durable_record_before_send_does_not_retry(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Crash(BaseException):
        pass

    def crash(*_: object) -> None:
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(dm_recovery.Recovery, "wake", crash)
        with pytest.raises(Crash):
            clock.run()
    assert set(dm_recovery.load(clock.ledger)) == {FIRST}
    assert clock.run() == 0
    assert clock.wake_keys() == []


def sent_reply(detail: str, *warnings: str) -> JSON:
    return {
        "warnings": list(warnings),
        "message": {
            "key": key(),
            "state": "sent",
            "route": "launch",
            "target": {"kind": "agent", "agent": "alder"},
            "detail": detail,
        },
    }


@pytest.mark.parametrize(
    ("reply", "outcome"),
    [
        ({"raw": ""}, "outcome unknown"),
        ({"status": "error", "exit": 1, "error": {"code": "launch_failed"}}, "failed"),
        ({"warnings": ["cannot launch 'alder': reason; the message waits"]}, "failed"),
        (
            {
                "status": "error",
                "exit": 1,
                "error": {"code": "launch_failed"},
                "message": {"state": "sent", "detail": "outcome unknown; start failed: timeout"},
            },
            "outcome unknown",
        ),
        (sent_reply("outcome unknown; push timed out"), "outcome unknown"),
        (
            sent_reply(
                "started with this prompt",
                f"key '{key()}' is already stored for bh_000000000001 with another target or text",
            ),
            "outcome unknown",
        ),
    ],
    ids=[
        "lost-reply",
        "explicit-failure",
        "queued-with-warning",
        "ambiguous-tmux",
        "sent-unknown",
        "key-conflict",
    ],
)
def test_failed_or_unknown_wake_logged_in_history_and_digest_and_not_retried(
    clock: Clock, capsys: pytest.CaptureFixture[str], reply: JSON, outcome: str
) -> None:
    (clock.config / "digest.toml").write_text('room = "reports"\nat = "00:00"')
    clock.replies["send"] = [reply]
    assert clock.run() == clock.run() == 0
    assert clock.wake_keys() == [key()]
    assert statuses(clock) == [outcome]
    assert clock.events()[0]["messages"] == [FIRST]
    captured = capsys.readouterr()
    assert clock.events()[0] in [json.loads(line) for line in captured.out.splitlines()]
    assert main(["log", "--state-dir", str(clock.state)]) == 0
    assert FIRST in capsys.readouterr().out
    assert (clock.tools / "digest-message").read_text().splitlines()[
        -1
    ] == f"Direct-message wake {outcome}: alder, {FIRST}"
    assert len(clock.steps("digest")) == 1


def test_a_delayed_digest_reports_failures_after_its_predecessor_without_repeats(
    clock: Clock,
) -> None:
    now = datetime.now()
    log = clock.state / NAME
    clock.replies["candidates:first"] = [page()]
    clock.state.mkdir(parents=True)
    previous = now - timedelta(days=2)
    observed = int((previous + timedelta(hours=12)).timestamp())
    body = {"event": dm_recovery.EVENT, "status": "failed", "target": "alder", "messages": [FIRST]}
    record_observation(log, observed, {**body, "at": observed})
    (clock.state / "digest.json").write_text(
        json.dumps({"sent": previous.strftime("%Y-%m-%d"), "seen": {}})
    )
    (clock.config / "digest.toml").write_text('room = "reports"\nat = "00:00"')
    clock.replies["digest"] = [
        {"ok": False, "error": {"code": "send_failed", "permanent": True}},
        {},
    ]
    assert clock.run() == 0
    progress = json.loads((clock.state / "digest.json").read_text())
    assert progress["seen"] == {}
    progress["sent"] = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    (clock.state / "digest.json").write_text(json.dumps(progress))
    assert clock.run() == 0
    assert (
        f"Direct-message wake failed: alder, {FIRST}"
        in (clock.tools / "digest-message").read_text()
    )
    progress = json.loads((clock.state / "digest.json").read_text())
    assert progress["seen"][dm_recovery.DIGEST_SEEN]
    progress["sent"] = previous.strftime("%Y-%m-%d")
    (clock.state / "digest.json").write_text(json.dumps(progress))
    assert clock.run() == 0
    assert (clock.tools / "digest-message").read_text().splitlines() == [
        f"Slime Mold, {now:%A %Y-%m-%d}"
    ]


def test_a_lost_reply_does_not_repeat_any_message_in_the_fresh_batch(clock: Clock) -> None:
    third = "cb_000000000003"
    original = page(row(age=30), row(SECOND, age=20), row(third))
    fresh = page(row(SECOND, age=20), row(third))
    clock.replies["candidates:first"] = [original, fresh, fresh]
    clock.replies["send"] = [{"raw": ""}]
    assert clock.run() == clock.run() == 0
    assert statuses(clock) == ["outcome unknown"]
    assert set(dm_recovery.load(clock.ledger)) == {SECOND, third}
    assert clock.wake_keys() == [key(SECOND)]


def test_ledger_prunes_expired_rows_and_does_not_evict_recent_rows_when_full(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dm_recovery, "CAPACITY", 1)
    clock.state.mkdir(parents=True)
    recent = {SECOND: int(time.time())}
    dm_recovery.save(clock.ledger, recent)
    assert clock.run() == 0
    assert clock.wake_keys() == []
    assert dm_recovery.load(clock.ledger) == recent
    dm_recovery.save(clock.ledger, {SECOND: int(time.time()) - 86460})
    assert clock.run() == 0
    assert set(dm_recovery.load(clock.ledger)) == {FIRST}
    assert clock.wake_keys() == [key()]


def test_recovery_wakes_who_the_installed_list_names_not_the_config_key(
    clock: Clock, tmp_path: Path
) -> None:
    clock.configure('["cedar"]')
    install_list(clock.config, tmp_path, "alder")
    assert clock.run() == 0
    assert clock.wake_keys() == [key()]


@pytest.mark.parametrize(
    ("found", "outcome"),
    [
        ('clock_recipients = ["cedar"]\n', (0, "")),
        ("clock_recipients = []\n", (1, "recipients.toml: expected only clock_recipients")),
    ],
)
def test_recovery_wakes_nobody_the_installed_list_leaves_out_or_cannot_say(
    clock: Clock,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    found: str,
    outcome: tuple[int, str],
) -> None:
    clock.configure('["alder"]')
    install_list(clock.config, tmp_path, "cedar").write_text(found)
    code, error = outcome
    assert clock.run() == code
    assert error in capsys.readouterr().err
    assert clock.wake_keys() == []
    assert not clock.ledger.exists()


@pytest.mark.parametrize(
    ("found", "reason"),
    [
        ('clock_recipients = ["cedar"]\n', "recipient-removed"),
        ("clock_recipients = [\n", "recovery send gate unavailable"),
    ],
)
def test_a_list_changed_or_damaged_during_recovery_stops_the_wake(
    clock: Clock, tmp_path: Path, found: str, reason: str
) -> None:
    path = install_list(clock.config, tmp_path, "alder")
    clock.replies["sessions"] = [{"sessions": [], "write": [str(path), found]}]
    assert clock.run() == 0
    assert [event.get("reason") for event in clock.events()] == [reason]
    assert clock.wake_keys() == []
    assert not clock.ledger.exists()


@pytest.mark.parametrize(
    ("listed", "code", "woken"), [("alder", 0, True), ("cedar", 0, False), (None, 1, False)]
)
def test_without_an_admin_list_recovery_wakes_only_who_the_installed_list_names(  # noqa: PLR0913, PLR0917
    clock: Clock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    listed: str | None,
    code: int,
    woken: bool,
) -> None:
    policy = service_policy.ClockPolicy(None, tmp_path / "paused")
    monkeypatch.setattr(service_policy, "installed_policy", lambda: policy)
    if listed is not None:
        install_list(clock.config, tmp_path, listed)
    assert clock.run() == code
    assert clock.wake_keys() == ([key()] if woken else [])
    if woken:
        (argv,) = clock.steps("send")
        assert argv[argv.index("--from") + 1] == "slimemold-clock"
