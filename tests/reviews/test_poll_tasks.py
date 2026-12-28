import json
import os
import sys
import time
from pathlib import Path

import pytest

from fixtures.rules_fixture import Checkout, install_list
from reviews.test_poll_idle import NOW, SYNC
from reviews.test_poll_send import World, lines
from slimemold import cli
from slimemold.commands import common as _cmd_common
from slimemold.commands import poll_rounds as _cmd_poll_rounds
from slimemold.config import service_policy
from slimemold.config.sync import Settings, load_settings
from slimemold.diagnostics.alerts import lock
from slimemold.reviews import poll_tasks, task_list
from slimemold.scheduler.clock_io import BOARD_SECONDS, ServiceError, Services

PRIVATE = "private text must stay in the list"
COMMAND = """
import fcntl, os, sys, time
from pathlib import Path

root = Path(__file__).parent
assert set(os.environ) <= {"LANG", "HOME", "PATH", "LC_CTYPE", "__CF_USER_TEXT_ENCODING"}
assert not sys.stdin.buffer.read(1)
if (root / "require-saved").exists():
    assert (root / "state/poll.json").exists()
    with (root / "state/poll.lock").open() as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
with (root / "calls").open("a") as out:
    print("read", file=out)
mode = (root / "mode").read_text()
print("private text must stay in the list", file=sys.stderr)
if mode == "timeout":
    import subprocess
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1.5); open(" + repr(str(root / "child-escaped")) + ", 'w').close()"])
    time.sleep(20)
if mode == "oversize":
    sys.stdout.buffer.write(b'{"schema_version":1,"tasks":[]}' + b" " * (3 * 1024 * 1024))
elif mode == "exit":
    sys.exit(7)
else:
    sys.stdout.buffer.write((root / "tasks").read_bytes())
"""


def task(n: int, area: str = "docs", **more: object) -> dict[str, object]:
    return {
        "uid": f"private-id-{n}",
        "key": f"P-{n}",
        "tags": ["gpu", PRIVATE, "non-listed"],
        "fields": {"area": area, "misc": PRIVATE},
        "title": PRIVATE,
        "body": PRIVATE,
        **more,
    }


class Tasks(World):
    def __init__(self, path: Path, patch: pytest.MonkeyPatch) -> None:
        super().__init__(path, patch)
        self.now = NOW
        patch.setattr(time, "time", lambda: self.now)
        program = path / "list.py"
        program.write_text(COMMAND)
        self.switch = path / task_list.CONFIG
        self.switch.write_text(
            f"list_command = {json.dumps([sys.executable, str(program)])}\n"
            'area_field = "area"\ntriage_recipient = "triage"\nallowed_tags = ["gpu"]\n'
            '[recipients]\ndocs = "alpha"\ncode = "beta"\n'
        )
        self.sync = path / "config/slimemold/config.toml"
        self.sync.parent.mkdir(parents=True)
        self.sync.write_text(SYNC.replace('"lead"', '"alpha", "beta", "triage"'))
        self.source = path / "tasks"
        self.mode = path / "mode"
        self.mode.write_text("ok")
        self.calls = path / "calls"
        self.write(task(1))

    def write(self, *rows: dict[str, object]) -> None:
        self.source.write_text(json.dumps({"schema_version": 1, "tasks": rows}))

    def preview(self) -> int:
        return cli.main(["poll", "--config", str(self.config), "--state-dir", str(self.state)])

    def entries(self) -> tuple[poll_tasks.Entry, ...]:
        return poll_tasks.load(self.state / poll_tasks.NAME).entries


@pytest.fixture
def tasks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Tasks:
    return Tasks(tmp_path, monkeypatch)


def test_absent_switch_leaves_ordinary_output(
    tasks: Tasks, capfd: pytest.CaptureFixture[str]
) -> None:
    tasks.switch.unlink()
    assert tasks.preview() == 0
    assert capfd.readouterr().out == ""
    assert tasks.run() == 0
    assert lines(capfd) == [{"event": "poll", "status": "baseline", "repo": "o/n", "at": NOW}]
    assert not tasks.calls.exists()
    assert not list(tasks.state.glob("*tasks*"))


def test_routing_preview_and_safe_projection(
    tasks: Tasks, capfd: pytest.CaptureFixture[str]
) -> None:
    tasks.write(
        task(1), task(2, "code"), task(3, PRIVATE), task(4, key=PRIVATE), task(5, fields={})
    )
    expected = [
        ("alpha", "Tasks waiting to be taken:\n- P-1 [gpu]\nTasks that could not be named: 1"),
        ("beta", "Tasks waiting to be taken:\n- P-2 [gpu]"),
        ("triage", "Tasks waiting to be taken:\n- P-3 [gpu]\n- P-5 [gpu]"),
    ]
    assert tasks.preview() == 0
    assert [(r["to"], r["text"]) for r in lines(capfd)] == [([t], msg) for t, msg in expected]
    assert not list(tasks.state.glob("*tasks*"))
    (tasks.source.parent / "require-saved").touch()
    assert tasks.run() == 0
    assert tasks.dms == expected
    assert PRIVATE not in str(capfd.readouterr())
    for path in tasks.state.iterdir():
        if path.is_file():
            assert PRIVATE.encode() not in path.read_bytes()
            assert b"private-id" not in path.read_bytes()
    tasks.now += poll_tasks.INTERVAL
    assert tasks.run() == tasks.preview() == 0
    assert tasks.dms == expected
    assert lines(capfd) == []


def test_batch_and_cadence(tasks: Tasks) -> None:
    tasks.write(*(task(i) for i in range(17)))
    assert tasks.run() == 0
    assert tasks.dms[0][1].splitlines()[1:] == [f"- P-{i} [gpu]" for i in range(15)]
    tasks.now += 599
    assert tasks.run() == 0
    assert tasks.calls.read_text().splitlines() == ["read"]
    assert tasks.dms[1][1].splitlines()[1:] == ["- P-15 [gpu]", "- P-16 [gpu]"]
    tasks.write()
    tasks.now += 1
    assert tasks.run() == 0
    assert tasks.calls.read_text().splitlines() == ["read", "read"]
    assert tasks.entries() == ()
    tasks.write(task(1))
    tasks.now += 600
    assert tasks.run() == 0
    assert tasks.dms[2:] == [("alpha", "Tasks waiting to be taken:\n- P-1 [gpu]")]


@pytest.mark.parametrize(
    "mode",
    [
        "exit",
        "timeout",
        "oversize",
        "malformed",
        "version",
        "missing-uid",
        "missing-key",
        "deep",
        "duplicate",
    ],
)
def test_failed_read_is_atomic(
    tasks: Tasks, mode: str, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    assert tasks.run() == 0
    paths = [tasks.state / s for s in (poll_tasks.NAME, "poll.json")]
    before = [p.read_bytes() for p in paths]
    tasks.mode.write_text(mode)
    if mode == "malformed":
        tasks.source.write_text(PRIVATE)
    if mode == "version":
        tasks.source.write_text('{"schema_version":true,"tasks":[]}')
    if mode.startswith("missing-"):
        tasks.write(task(2), task(3, **{mode.removeprefix("missing-"): ""}))
    if mode == "deep":
        tasks.source.write_text("[" * 2000)
    if mode == "duplicate":
        tasks.write(task(2), task(3, uid="private-id-2"))
    if mode == "timeout":
        monkeypatch.setattr(task_list, "SECONDS", 1.0)
    tasks.now += 600
    started = time.monotonic()
    assert tasks.run() == tasks.run() == 0
    if mode == "timeout":
        assert time.monotonic() - started < 5
        time.sleep(1.6)
        assert not tasks.source.with_name("child-escaped").exists()
    assert [p.read_bytes() for p in paths] == before
    assert tasks.calls.read_text().splitlines() == ["read", "read"]
    assert len(tasks.dms) == 1
    output = capfd.readouterr()
    assert PRIVATE not in str(output)
    assert '"status": "tasks-unread"' in output.out
    if mode == "oversize":
        assert "list output too large" in output.out
    if mode == "exit":
        assert "list exited with status 7" in output.out


def test_a_command_that_exits_before_the_kill_is_reaped(monkeypatch: pytest.MonkeyPatch) -> None:
    killed = []

    def refused(pid: int, _sig: int) -> None:
        os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)
        killed.append(pid)
        raise PermissionError

    monkeypatch.setattr(os, "killpg", refused)
    with pytest.raises(task_list.ReadError, match="too large"):
        task_list.output(("/usr/bin/head", "-c", "2000000", "/dev/zero"), os.environ)
    with pytest.raises(ChildProcessError):
        os.waitpid(killed[0], os.WNOHANG)


def test_failed_dm_and_reroute(tasks: Tasks) -> None:
    tasks.refuse = ServiceError(PRIVATE)
    assert tasks.run() == 0
    assert [(e.status, e.tries) for e in tasks.entries()] == [("pending", 1)]
    tasks.switch.write_text(tasks.switch.read_text().replace('docs = "alpha"', 'docs = "beta"'))
    tasks.refuse = None
    assert tasks.run() == 0
    assert tasks.dms == []
    tasks.now += 600
    assert tasks.run() == 0
    assert tasks.dms == [("beta", "Tasks waiting to be taken:\n- P-1 [gpu]")]
    assert [(e.to, e.status) for e in tasks.entries()] == [("beta", "told")]


def test_retry_and_exhaustion(tasks: Tasks, capfd: pytest.CaptureFixture[str]) -> None:
    tasks.refuse = ServiceError(PRIVATE)
    assert [tasks.run() for _ in range(4)] == [0] * 4
    events = lines(capfd)
    assert [(r["status"], r.get("reason")) for r in events if r.get("kind") == "task-pickup"] == [
        ("send-failed", None),
        ("send-failed", None),
        ("gave-up", "delivery attempts exhausted"),
    ]
    assert [e.status for e in tasks.entries()] == ["exhausted"]
    tasks.write()
    tasks.now += 600
    assert tasks.run() == 0
    tasks.write(task(1))
    tasks.now += 600
    assert tasks.run() == 0
    tasks.refuse = None
    assert tasks.run() == 0
    assert [e.status for e in tasks.entries()] == ["told"]


def test_lost_write_repeats_one_batch(tasks: Tasks, monkeypatch: pytest.MonkeyPatch) -> None:
    tasks.write(task(1), task(2, "code"))
    original = poll_tasks.save

    def lose(path: Path, ledger: poll_tasks.Ledger) -> None:
        if tasks.dms:
            raise OSError("fixture")
        original(path, ledger)

    with monkeypatch.context() as patch:
        patch.setattr(poll_tasks, "save", lose)
        assert tasks.run() == 0
    assert [task[0] for task in tasks.dms] == ["alpha"]
    assert tasks.run() == tasks.run() == 0
    assert [task[0] for task in tasks.dms] == ["alpha", "alpha", "beta"]


def test_stored_receipt_settles_without_reposting(tasks: Tasks) -> None:
    tasks.wake, tasks.handed = "pending", "bh_0123456789ab"
    assert tasks.run() == 0
    assert [(e.status, e.message) for e in tasks.entries()] == [("pending", "cb_0123456789ab")]
    tasks.receipts[0]["ping_state"] = "sent"
    assert tasks.run() == 0
    assert tasks.asked == ["cb_0123456789ab"]
    assert [e.status for e in tasks.entries()] == ["told"]
    assert len(tasks.dms) == 1


def clock_poll(
    tasks: Tasks,
    patch: pytest.MonkeyPatch,
    administrator_list: frozenset[str] | None = frozenset({"alpha", "beta"}),
) -> tuple[list[str], Path, service_policy.ClockPolicy]:
    paths = _cmd_common.ClockPaths(tasks.sync.parents[2], tasks.sync.parents[1], tasks.state, {})
    tasks.config = tasks.config.rename(tasks.sync.with_name("poll.toml"))
    tasks.switch = tasks.switch.rename(tasks.sync.with_name(task_list.CONFIG))
    marker = tasks.source.with_name("paused")
    policy = service_policy.ClockPolicy(administrator_list, marker)
    patch.setattr(_cmd_common, "clock_paths", lambda args: paths)
    patch.setattr(_cmd_common, "service_paths", lambda p: p)
    patch.setattr(service_policy, "installed_policy", lambda: policy)
    patch.setattr(service_policy, "require_protected_directory", lambda *args: None)
    return ["poll", "--as-clock", "--apply"], marker, policy


@pytest.mark.parametrize(
    ("setting", "replacement", "expected"),
    [
        (None, None, ("alpha", "- P-1 [gpu]")),
        ('docs = "alpha"', 'docs = "beta"', ("beta", "- P-1 [gpu]")),
        ('["gpu"]', "[]", ("alpha", "- P-1")),
    ],
)
def test_settings_changed_during_final_recipient_read(
    tasks: Tasks,
    monkeypatch: pytest.MonkeyPatch,
    setting: str | None,
    replacement: str | None,
    expected: tuple[str, str],
) -> None:
    args, _, _ = clock_poll(tasks, monkeypatch)
    original = tasks.switch.read_text()

    def change_settings(path: Path, *, account_home: Path | None = None) -> Settings:
        result = load_settings(path, account_home=account_home)
        if tasks.calls.exists():
            if setting is None:
                tasks.switch.unlink()
            else:
                assert replacement is not None
                tasks.switch.write_text(original.replace(setting, replacement))
        return result

    with monkeypatch.context() as patch:
        patch.setattr(_cmd_poll_rounds, "load_settings", change_settings)
        assert cli.main(args) == 0
    assert tasks.dms == []
    assert [(e.to, e.status, e.tries) for e in tasks.entries()] == [("alpha", "pending", 0)]
    if setting is None:
        tasks.switch.write_text(original)
    tasks.now += 600
    assert cli.main(args) == 0
    target, line = expected
    assert tasks.dms == [(target, f"Tasks waiting to be taken:\n{line}")]


@pytest.mark.parametrize("point", ["initial", "recipient-read", "dispatch", "revoked"])
def test_pause_before_post(tasks: Tasks, point: str, monkeypatch: pytest.MonkeyPatch) -> None:
    args, marker, policy = clock_poll(tasks, monkeypatch)
    held = _cmd_common.held

    def pause_in_dispatch(delivery: _cmd_common.PollDelivery, target: str | None) -> str | None:
        if point == "initial" and tasks.calls.exists():
            marker.touch()
        return held(delivery, target)

    read_recipients = False

    def read_sync(path: Path, *, account_home: Path | None = None) -> Settings:
        nonlocal read_recipients
        result = load_settings(path, account_home=account_home)
        if tasks.calls.exists():
            read_recipients = True
            if point == "recipient-read":
                marker.touch()
        return result

    with monkeypatch.context() as patch:

        def final_policy() -> service_policy.ClockPolicy:
            if read_recipients and point == "dispatch":
                marker.touch()
            if read_recipients and point == "revoked":
                return service_policy.ClockPolicy(frozenset({"beta"}), marker)
            return policy

        patch.setattr(service_policy, "installed_policy", final_policy)
        patch.setattr(_cmd_common, "held", pause_in_dispatch)
        patch.setattr(_cmd_poll_rounds, "load_settings", read_sync)
        assert cli.main(args) == 0
    assert marker.exists() == (point != "revoked")
    assert tasks.dms == []
    assert [(e.status, e.tries) for e in tasks.entries()] == [("pending", 0)]
    marker.unlink(missing_ok=True)
    assert cli.main(args) == 0
    assert [e.status for e in tasks.entries()] == ["told"]


def test_lock_and_budget(tasks: Tasks, monkeypatch: pytest.MonkeyPatch) -> None:
    tasks.state.mkdir()
    with lock(tasks.state / "tasks.lock"):
        assert tasks.run() == 0
    monkeypatch.setattr(_cmd_poll_rounds, "POLL_SECONDS", 0)
    monkeypatch.setattr(_cmd_poll_rounds, "POLL_SEND_SECONDS", 0)
    assert tasks.run() == 0
    assert not tasks.calls.exists()


@pytest.mark.parametrize("confirm_before_return", [True, False])
def test_route_returns_while_uid_stays_listed(tasks: Tasks, confirm_before_return: bool) -> None:
    tasks.wake, tasks.handed = "pending", "bh_0123456789ab"
    assert tasks.run() == 0
    tasks.write(task(1, "code"))
    tasks.now += 600
    if confirm_before_return:
        tasks.receipts[0]["ping_state"] = "sent"
    tasks.wake = "sent"
    assert tasks.run() == 0
    tasks.write(task(1))
    tasks.now += 600
    tasks.receipts = [{"recipient": "alpha", "ping_state": "sent"}]
    assert tasks.run() == 0
    assert [target for target, _ in tasks.dms] == ["alpha", "beta"]
    assert {(e.to, e.status) for e in tasks.entries()} == {("alpha", "told"), ("beta", "told")}


def test_mixed_exhaustion_counts_only_finished_items(
    tasks: Tasks, capfd: pytest.CaptureFixture[str]
) -> None:
    tasks.refuse = ServiceError(PRIVATE)
    assert tasks.run() == tasks.run() == 0
    capfd.readouterr()
    tasks.write(task(1), task(2))
    tasks.now += 600
    assert tasks.run() == 0
    assert {(r["status"], r["count"]) for r in lines(capfd)} == {("gave-up", 1), ("send-failed", 1)}
    assert {(e.status, e.tries) for e in tasks.entries()} == {("exhausted", 0), ("pending", 1)}


def test_failed_refresh_holds_pending_batch(tasks: Tasks) -> None:
    tasks.refuse = ServiceError(PRIVATE)
    assert tasks.run() == 0
    initial = tasks.entries()
    tasks.now += 600
    tasks.mode.write_text("exit")
    tasks.refuse = None
    assert tasks.run() == tasks.run() == 0
    assert tasks.entries() == initial
    assert tasks.dms == []
    tasks.now += 600
    tasks.mode.write_text("ok")
    assert tasks.run() == 0
    assert [e.status for e in tasks.entries()] == ["told"]


def test_tag_heavy_batches_fit_callboard(tasks: Tasks) -> None:
    tags = [f"tag-{i:020}" for i in range(200)]
    tasks.switch.write_text(tasks.switch.read_text().replace('["gpu"]', json.dumps(tags)))
    tasks.write(*(task(i, tags=tags) for i in range(15)))
    for _ in range(5):
        assert tasks.run() == 0
    bodies = [body for _, body in tasks.dms]
    assert len(bodies) > 1
    assert all(len(body.encode()) <= 60 * 1024 for body in bodies)
    assert sum(body.count("\n- P-") for body in bodies) == 15
    assert all(e.status == "told" for e in tasks.entries())


def test_slow_receipts_leave_a_send_slot_and_rotate(
    tasks: Tasks, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = {name: f"cb_{n:012x}" for n, name in enumerate(("alpha", "beta", "triage"))}

    def post(*args: str) -> dict[str, object]:
        reply = tasks.board(*args)
        message = reply["message"]
        assert isinstance(message, dict)
        message["id"] = ids[args[1]]
        return reply

    monkeypatch.setattr(Services, "board", staticmethod(post))
    tasks.wake, tasks.handed = "pending", "bh_0123456789ab"
    tasks.write(task(1), task(2, "code"))
    assert tasks.run() == 0
    tasks.write(task(1), task(2, "code"), *(task(i, "unknown") for i in range(3, 35)))
    tasks.now += 600
    elapsed = 0.0
    checked: list[str] = []

    def slow(*args: str) -> dict[str, object]:
        nonlocal elapsed
        if args[0] == "receipts":
            elapsed += BOARD_SECONDS
            checked.append(args[1])
            return {
                "receipts": [
                    {"recipient": r, "ping_state": "pending", "bellhop_id": "bh_0123456789ab"}
                    for r in ("alpha", "beta")
                ]
            }
        elapsed += 8
        return post(*args)

    monkeypatch.setattr(Services, "board", staticmethod(slow))
    monkeypatch.setattr(time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(_cmd_poll_rounds, "POLL_SECONDS", 5)
    monkeypatch.setattr(_cmd_poll_rounds, "POLL_SEND_SECONDS", BOARD_SECONDS)
    assert tasks.run() == 0
    assert [r for r, _ in tasks.dms] == ["alpha", "beta", "triage"]
    assert checked == []
    assert tasks.run() == 0
    assert checked == [ids["alpha"]]
    assert tasks.run() == tasks.run() == 0
    assert checked == [ids["alpha"], ids["beta"]]


def test_read_budget_after_reservation(tasks: Tasks, monkeypatch: pytest.MonkeyPatch) -> None:
    elapsed = 0.0
    reserve = poll_tasks.reserve

    def slow_reserve(directory: Path, now: int) -> None:
        nonlocal elapsed
        reserve(directory, now)
        elapsed += 0.5

    monkeypatch.setattr(_cmd_poll_rounds, "POLL_SECONDS", 0)
    monkeypatch.setattr(_cmd_poll_rounds, "POLL_SEND_SECONDS", task_list.SECONDS + 0.25)
    monkeypatch.setattr(time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(poll_tasks, "reserve", slow_reserve)
    assert tasks.run() == 0
    assert poll_tasks.last_attempt(tasks.state) == tasks.now
    assert not tasks.calls.exists()
    assert tasks.entries() == ()


def test_receipt_budget_after_settings_read(tasks: Tasks, monkeypatch: pytest.MonkeyPatch) -> None:
    tasks.wake, tasks.handed = "pending", "bh_0123456789ab"
    assert tasks.run() == 0
    initial = tasks.entries()
    assert [(e.message, e.tries) for e in initial] == [("cb_0123456789ab", 0)]
    settings = task_list.settings
    elapsed = 0.0

    def slow_settings(path: Path) -> task_list.Settings | None:
        nonlocal elapsed
        elapsed += 0.5
        return settings(path)

    with monkeypatch.context() as patch:
        patch.setattr(_cmd_poll_rounds, "POLL_SECONDS", 0)
        patch.setattr(_cmd_poll_rounds, "POLL_SEND_SECONDS", BOARD_SECONDS + 0.75)
        patch.setattr(time, "monotonic", lambda: elapsed)
        patch.setattr(task_list, "settings", slow_settings)
        assert tasks.run() == 0
    assert tasks.asked == []
    assert tasks.entries() == initial
    tasks.receipts[0]["ping_state"] = "sent"
    assert tasks.run() == 0
    assert tasks.asked == ["cb_0123456789ab"]
    assert [e.status for e in tasks.entries()] == ["told"]


def test_an_installed_task_rule_keeps_what_was_told_until_a_route_changes(
    tasks: Tasks, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    args, marker, _ = clock_poll(tasks, monkeypatch)
    everyone = service_policy.ClockPolicy(frozenset({"alpha", "beta", "triage"}), marker)
    monkeypatch.setattr(service_policy, "installed_policy", lambda: everyone)
    definitions = Checkout(tmp_path / "definitions", tasks.sync)
    (definitions.repo / "agents").mkdir(parents=True)
    definitions.git("init", "-q")
    tasks.sync.write_text(
        tasks.sync.read_text().replace(
            'agents_dir = "."', f"agents_dir = {json.dumps(str(definitions.repo / 'agents'))}"
        )
    )
    tasks.write(task(1), task(2, "infra"))
    assert cli.main(args) == 0
    told = [
        ("alpha", "Tasks waiting to be taken:\n- P-1 [gpu]"),
        ("triage", "Tasks waiting to be taken:\n- P-2 [gpu]"),
    ]
    assert tasks.dms == told
    hand_written = tasks.switch.read_bytes()
    definitions.source(task_list.CONFIG, hand_written)
    assert definitions.pin(definitions.commit()) == 0
    assert tasks.switch.is_symlink()
    tasks.now += 600
    assert cli.main(args) == 0
    assert tasks.calls.read_text().splitlines() == ["read", "read"]
    assert tasks.dms == told
    definitions.source(task_list.CONFIG, hand_written + b'infra = "beta"\n')
    assert definitions.pin(definitions.commit()) == 0
    tasks.now += 600
    assert cli.main(args) == 0
    assert tasks.dms == [*told, ("beta", "Tasks waiting to be taken:\n- P-2 [gpu]")]


def test_a_linked_task_ledger_is_still_refused(
    tasks: Tasks, capfd: pytest.CaptureFixture[str]
) -> None:
    assert tasks.run() == 0
    ledger = tasks.state / poll_tasks.NAME
    moved = ledger.rename(tasks.state / "moved")
    ledger.symlink_to(moved)
    tasks.write(task(1), task(2))
    tasks.now += 600
    capfd.readouterr()
    assert tasks.run() == 0
    assert len(tasks.dms) == 1
    assert tasks.calls.read_text().splitlines() == ["read"]
    assert f'"reason": "{poll_tasks.NAME} unreadable"' in capfd.readouterr().out


@pytest.mark.parametrize("run", ["person", "limited", "no-admin-list"])
@pytest.mark.parametrize("listed", ["alpha", "beta"])
def test_waiting_tasks_follow_the_installed_list_not_the_config_key(  # noqa: PLR0913, PLR0917
    tasks: Tasks,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    run: str,
    listed: str,
) -> None:
    service = run != "person"
    wrong = "beta" if listed == "alpha" else "alpha"
    tasks.sync.write_text(SYNC.replace('"lead"', f'"{wrong}"'))
    install_list(tasks.sync.parent, tmp_path, listed)
    args = None
    if run == "limited":
        args = clock_poll(tasks, monkeypatch)[0]
    if run == "no-admin-list":
        args = clock_poll(tasks, monkeypatch, None)[0]
    told = ["alpha"] if listed == "alpha" else []
    assert (cli.main(["poll", "--as-clock"]) if service else tasks.preview()) == 0
    assert [e["to"] for e in lines(capfd) if e.get("kind") == "task-pickup"] == [[t] for t in told]
    assert (cli.main(args) if args else tasks.run()) == 0
    assert [to for to, _ in tasks.dms] == told
