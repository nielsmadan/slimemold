import json
import os
import stat
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from reviews.test_waiting import DAY, HOUR, Waits, keys, requested, task, utc
from reviews.test_waiting import waits as waits  # noqa: PLC0414
from reviews.test_waiting_snooze import history_events, snooze_cmd
from reviews.test_work import NOW, pull
from reviews.test_work import fleet as fleet  # noqa: PLC0414
from slimemold.cli import main
from slimemold.commands import common as _cmd_common
from slimemold.commands import poll as _cmd_poll
from slimemold.config import clock_install, service_policy
from slimemold.diagnostics.alerts import lock as alerts_lock
from slimemold.reviews import poll, poll_memory, pull_list, waiting
from slimemold.reviews.github import Requests, Unreachable
from slimemold.runtime.events import STDOUT
from slimemold.scheduler.clock_io import Services

REAL_STORE_PULL_LIST = _cmd_poll.store_pull_list
REAL_TIME = time.time


def open_pull(  # noqa: PLR0913
    number: int,
    *,
    author: str = "dev",
    title: str = "",
    draft: bool = False,
    head: str = "a" * 40,
    checks: str | None = "SUCCESS",
    mergeable: str = "MERGEABLE",
    requested_users: tuple[str, ...] = (),
    reviews: tuple[poll.Review, ...] = (),
    complete: bool = True,
) -> poll.Pull:
    stamp = utc(NOW - HOUR)
    return poll.Pull(
        number=number,
        author=author,
        draft=draft,
        head=head,
        checks=checks,
        mergeable=mergeable,
        requested=frozenset(requested_users),
        reviews=reviews,
        complete=complete,
        listed=poll.Listed(title or f"Change {number}", None, stamp, stamp),
    )


def listed_snap(*pulls: poll.Pull, truncated: bool = False) -> poll.Snapshot:
    return poll.Snapshot(
        "m" * 40,
        "SUCCESS",
        None,
        pulls,
        (),
        truncated=truncated,
        has_listing=True,
        releases=(),
    )


def collect_cmd(
    waits: Waits,
    capsys: pytest.CaptureFixture[str],
    *,
    at: float | None = None,
    config: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    capsys.readouterr()
    now = float(waits.clock) if at is None else at
    waits.patch.setattr(time, "time", lambda: now)
    cfg = config or (waits.fleet.root / "poll.toml")
    code = main(["waiting", "collect", "--config", str(cfg), "--state-dir", str(waits.fleet.state)])
    waits.patch.setattr(time, "time", lambda: float(waits.clock))
    out = capsys.readouterr().out.strip()
    assert len(out.splitlines()) == 1
    return code, json.loads(out)


def refresh_cmd(
    waits: Waits,
    capsys: pytest.CaptureFixture[str],
    *,
    at: float | None = None,
    config: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    capsys.readouterr()
    now = float(waits.clock) if at is None else at
    waits.patch.setattr(time, "time", lambda: now)
    cfg = config or (waits.fleet.root / "poll.toml")
    code = main(["waiting", "refresh", "--config", str(cfg), "--state-dir", str(waits.fleet.state)])
    waits.patch.setattr(time, "time", lambda: float(waits.clock))
    out = capsys.readouterr().out.strip()
    assert len(out.splitlines()) == 1
    return code, json.loads(out)


def bind_direct(
    waits: Waits,
    direct_map: dict[str, poll.Snapshot | Exception],
    *,
    recorded: list[str] | None = None,
) -> None:
    def fake_fetch(slug: str, _token: str, **_: object) -> poll.Snapshot:
        if recorded is not None:
            recorded.append(slug)
        reply = direct_map.get(slug, listed_snap())
        if isinstance(reply, Exception):
            raise reply
        return reply

    waits.patch.setattr(_cmd_poll, "fetch", fake_fetch)


def test_poll_apply_creates_waiting_requests_dir_with_mode_0700(waits: Waits) -> None:
    req_dir = waits.fleet.state / waiting.REQUESTS_DIR
    assert not req_dir.exists()
    waits.poll()
    assert req_dir.is_dir()
    assert stat.S_IMODE(req_dir.stat().st_mode) == 0o700


def test_merged_and_approved_pulls_leave_although_pulls_json_stays_unchanged(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    for_keeper = pull_list.Waiting("maintainer", "keeper")
    waits.fleet.pulls(
        pull(10, "Merged PR", waiting_for=for_keeper),
        pull(11, "Approved PR", waiting_for=for_keeper),
        pull(12, "Still waiting", waiting_for=for_keeper),
    )
    waits.poll()
    assert keys(waits.shown(capsys)) == ["o/project#10", "o/project#11", "o/project#12"]
    pulls_before = (waits.fleet.state / pull_list.NAME).read_bytes()
    poll_mem_before = (waits.fleet.state / poll_memory.NAME).read_bytes()

    snap = listed_snap(
        open_pull(11, reviews=(poll.Review("keeper", "APPROVED", "a" * 40),)),
        open_pull(
            12, requested_users=("keeper",), reviews=(poll.Review("rev", "APPROVED", "a" * 40),)
        ),
    )
    bind_direct(waits, {"o/project": snap})

    code, said = collect_cmd(waits, capsys, at=NOW + 10)
    assert code == 0
    assert said["event"] == "waiting-collect"
    assert said["status"] == "collected"
    assert said["complete"] is True
    assert said["problems"] == []
    assert said["refreshed_at"] == utc(NOW + 10)

    assert keys(waits.shown(capsys, at=NOW + 10)) == ["o/project#12"]
    assert (waits.fleet.state / pull_list.NAME).read_bytes() == pulls_before
    assert (waits.fleet.state / poll_memory.NAME).read_bytes() == poll_mem_before


def test_only_watched_repos_with_present_prs_are_read_and_run_in_parallel(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    (waits.fleet.root / "poll.toml").write_text(
        'dev = "dev"\n'
        'review = "rev"\n'
        'maintainer = "keeper"\n'
        'alerts_room = "alerts"\n'
        '[reviewers]\nlead = ["rev"]\n'
        '[repo."o/alpha"]\nlead = "lead"\nreview = "maintainer"\n'
        '[repo."o/beta"]\nlead = "lead"\nreview = "maintainer"\n'
        '[repo."o/quiet"]\nlead = "lead"\nreview = "maintainer"\n'
    )
    for_keeper = pull_list.Waiting("maintainer", "keeper")

    def repo_pull(slug: str, num: int) -> pull_list.Item:
        return pull_list.Item(
            num,
            f"https://github.com/{slug}/pull/{num}",
            f"PR {num}",
            "open",
            "lead",
            "a" * 40,
            "passing",
            False,
            NOW - 120,
            NOW - 60,
            None,
            None,
            None,
            None,
            None,
            pull_list.Answers(None, None),
            None,
            None,
            for_keeper,
        )

    pull_list.save(
        waits.fleet.state / pull_list.NAME,
        {
            "o/alpha": pull_list.Entry(NOW - 60, True, (repo_pull("o/alpha", 1),)),
            "o/beta": pull_list.Entry(NOW - 60, True, (repo_pull("o/beta", 2),)),
            "o/quiet": pull_list.Entry(NOW - 60, True, ()),
        },
        "dev",
        None,
    )
    waits.poll()

    barrier = threading.Barrier(2, timeout=3.0)
    read_repos: list[str] = []

    def parallel_fetch(slug: str, _token: str, **_: object) -> poll.Snapshot:
        read_repos.append(slug)
        barrier.wait()
        return listed_snap()

    waits.patch.setattr(_cmd_poll, "fetch", parallel_fetch)

    code, said = collect_cmd(waits, capsys, at=NOW + 10)
    assert code == 0
    assert said["complete"] is True
    assert set(read_repos) == {"o/alpha", "o/beta"}


def test_older_poll_reading_does_not_bring_removed_row_back_and_newer_poll_supersedes(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    for_keeper = pull_list.Waiting("maintainer", "keeper")
    waits.fleet.pulls(pull(10, "Merged PR", waiting_for=for_keeper))
    waits.poll(at=NOW)
    assert keys(waits.shown(capsys)) == ["o/project#10"]

    bind_direct(waits, {"o/project": listed_snap()})
    assert collect_cmd(waits, capsys, at=NOW + 15)[0] == 0
    assert keys(waits.shown(capsys, at=NOW + 15)) == []

    # An overlapping poll read o/project at NOW + 10 (before merge) and saves pulls.json + runs
    # waiting_round AFTER the refresh; even with lagging search, #10 must stay gone.
    pull_list.save(
        waits.fleet.state / pull_list.NAME,
        {
            "o/project": pull_list.Entry(
                NOW + 10, True, (pull(10, "Merged PR", waiting_for=for_keeper),)
            ),
            "o/other": pull_list.Entry(NOW + 10, True, ()),
        },
        "dev",
        None,
    )
    waits.answer = Requests((requested(10, ago=HOUR),))
    poll_cfg = waits.fleet.root / "poll.toml"
    settings = poll.load_settings(poll_cfg)
    assert settings is not None
    paths = _cmd_common.ClockPaths(
        waits.fleet.root, waits.fleet.root, waits.fleet.state, {"PATH": os.defpath}, None
    )
    delivery = _cmd_common.PollDelivery(
        settings, Services(paths.env), (), paths, as_clock=False, faults=[]
    )
    waits.clock = NOW + 20
    waits.patch.setattr(time, "time", lambda: float(NOW + 20))
    _cmd_poll.waiting_round(poll_cfg, delivery, STDOUT, time.monotonic() + 60)
    assert keys(waits.shown(capsys, at=NOW + 20)) == []

    # Same-second read_at == gone_at also keeps #10 out.
    pull_list.save(
        waits.fleet.state / pull_list.NAME,
        {
            "o/project": pull_list.Entry(
                NOW + 15, True, (pull(10, "Merged PR", waiting_for=for_keeper),)
            ),
            "o/other": pull_list.Entry(NOW + 15, True, ()),
        },
        "dev",
        None,
    )
    _cmd_poll.waiting_round(poll_cfg, delivery, STDOUT, time.monotonic() + 60)
    assert keys(waits.shown(capsys, at=NOW + 20)) == []

    # A later poll (NOW + 300 > NOW + 15) drops the gone entry and shows new waiting PR #20.
    pull_list.save(
        waits.fleet.state / pull_list.NAME,
        {
            "o/project": pull_list.Entry(
                NOW + 300, True, (pull(20, "New PR", waiting_for=for_keeper),)
            ),
            "o/other": pull_list.Entry(NOW + 300, True, ()),
        },
        "dev",
        None,
    )
    waits.answer = Requests(())
    waits.clock = NOW + 300
    waits.patch.setattr(time, "time", lambda: float(NOW + 300))
    _cmd_poll.waiting_round(poll_cfg, delivery, STDOUT, time.monotonic() + 60)
    assert keys(waits.shown(capsys, at=NOW + 300)) == ["o/project#20"]
    stored = waiting.load(waits.fleet.state / waiting.NAME)
    assert stored is not None
    assert stored.gone == {}


def test_lagging_search_and_team_requests_decided_by_direct_read(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.answer = Requests(
        (
            requested(40, ago=HOUR, repo="o/project"),  # external PR approved on head
            requested(41, ago=None, repo="o/project"),  # team request, not yet decided
            requested(42, ago=None, repo="o/project"),  # team request, approved on head
            requested(43, ago=HOUR, repo="o/project"),  # closed/merged external PR
            requested(44, ago=HOUR, repo="o/project"),  # converted to draft
            requested(45, ago=HOUR, repo="o/project"),  # checks failing
            requested(46, ago=HOUR, repo="o/project"),  # decided then re-requested by name
            requested(99, ago=HOUR, repo="other/unwatched"),  # unwatched stays from search
        )
    )
    waits.poll()

    # Search index lags and returns all 8 PRs; direct read of o/project decides for o/project.
    snap = listed_snap(
        open_pull(
            40,
            author="contrib",
            reviews=(poll.Review("keeper", "APPROVED", "a" * 40),),
        ),
        open_pull(41, author="contrib"),
        open_pull(
            42,
            author="contrib",
            reviews=(poll.Review("keeper", "APPROVED", "a" * 40),),
        ),
        open_pull(44, author="contrib", draft=True, requested_users=("keeper",)),
        open_pull(45, author="contrib", checks="FAILURE", requested_users=("keeper",)),
        open_pull(
            46,
            author="contrib",
            requested_users=("keeper",),
            reviews=(poll.Review("keeper", "APPROVED", "a" * 40),),
        ),
    )
    bind_direct(waits, {"o/project": snap})

    code, said = collect_cmd(waits, capsys, at=NOW + 10)
    assert code == 0
    assert said["complete"] is True
    assert keys(waits.shown(capsys, at=NOW + 10)) == [
        "o/project#46",
        "other/unwatched#99",
        "o/project#41",
    ]


def test_a_bot_stays_named_when_its_pull_request_moves_to_the_listed_place(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    keeper = pull_list.Waiting("maintainer", "keeper")
    # Both places hold #30 in the first round; #31 and #14 are a person's.
    waits.fleet.pulls(
        pull(30, "Bump urllib3", waiting_for=keeper),
        pull(14, "Waits for the keeper", waiting_for=keeper),
    )
    waits.answer = Requests((requested(30, ago=HOUR, bot="dependabot"), requested(31, ago=HOUR)))
    waits.poll()
    assert {item["key"]: item.get("bot") for item in waits.shown(capsys)["items"]} == {
        "o/project#30": "dependabot",
        "o/project#31": None,
        "o/project#14": None,
    }

    # The review request is gone, so only the listed place holds #30; the field stays.
    waits.answer = Requests((requested(31, ago=HOUR),))
    waits.poll(at=NOW + 60)
    stored = waiting.load(waits.fleet.state / waiting.NAME)
    assert stored is not None
    assert [item.key for item in stored.search.items] == ["o/project#31"]
    assert sorted(item.key for item in stored.listed.items) == ["o/project#14", "o/project#30"]
    assert {item["key"]: item.get("bot") for item in waits.shown(capsys, at=NOW + 60)["items"]} == {
        "o/project#30": "dependabot",
        "o/project#31": None,
        "o/project#14": None,
    }

    # Once the pull request leaves the list, its entry leaves the stored map.
    waits.fleet.pulls(pull(14, "Waits for the keeper", waiting_for=keeper))
    waits.poll(at=NOW + 120)
    stored = waiting.load(waits.fleet.state / waiting.NAME)
    assert stored is not None
    assert stored.bots == {}


def test_task_done_leaves_and_new_task_appears(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.fleet.tasks(
        task(1, who="lead", tags=("for-keeper",)),
        task(2, state="blocked", why="waits for Ada"),
    )
    waits.poll()
    assert keys(waits.shown(capsys)) == ["P-1", "P-2"]

    waits.fleet.tasks(
        task(2, state="blocked", why="waits for Ada"),
        task(3, who="lead", tags=("for-keeper",)),
    )
    bind_direct(waits, {})
    code, said = collect_cmd(waits, capsys, at=NOW + 60)
    assert code == 0
    assert said["complete"] is True
    shown = waits.shown(capsys, at=NOW + 60)["items"]
    assert [(i["key"], i["since"]) for i in shown] == [
        ("P-2", utc(NOW)),
        ("P-3", utc(NOW + 60)),
    ]


def start_watcher(
    req_dir: Path, poll_cfg: str, state_dir: str
) -> tuple[threading.Event, threading.Thread]:
    stop = threading.Event()

    def loop() -> None:
        while not stop.is_set():
            if any(req_dir.iterdir()):
                main(["waiting", "collect", "--config", poll_cfg, "--state-dir", state_dir])
            else:
                time.sleep(0.01)

    thread = threading.Thread(target=loop)
    thread.start()
    return stop, thread


def test_three_refresh_calls_cause_at_most_two_collections(
    waits: Waits, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits.poll()
    monkeypatch.setattr(time, "time", REAL_TIME)
    monkeypatch.setattr(waiting, "REFRESH_POLL", 0.01)
    monkeypatch.setattr(waiting, "PICKUP_TIMEOUT", 2.0)
    monkeypatch.setattr(waiting, "REFRESH_TIMEOUT", 5.0)

    collections = 0
    first_started = threading.Event()
    allow_first_finish = threading.Event()
    guard = threading.Lock()

    def slow_search(_reviewer: str, _token: str) -> Requests:
        nonlocal collections
        with guard:
            collections += 1
            n = collections
        if n == 1:
            first_started.set()
            allow_first_finish.wait(3.0)
        return Requests(())

    monkeypatch.setattr(_cmd_poll, "review_requests", slow_search)
    bind_direct(waits, {})

    poll_cfg = str(waits.fleet.root / "poll.toml")
    state_dir = str(waits.fleet.state)
    req_dir = waiting.ensure_requests_dir(waits.fleet.state)
    stop_watcher, watcher_thread = start_watcher(req_dir, poll_cfg, state_dir)
    codes: list[int] = []

    def run_refresh() -> None:
        codes.append(main(["waiting", "refresh", "--config", poll_cfg, "--state-dir", state_dir]))

    try:
        t1 = threading.Thread(target=run_refresh)
        t1.start()
        assert first_started.wait(3.0)
        t2 = threading.Thread(target=run_refresh)
        t3 = threading.Thread(target=run_refresh)
        t2.start()
        t3.start()
        deadline = time.monotonic() + 2.0
        while len(list(req_dir.iterdir())) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(list(req_dir.iterdir())) == 2
        allow_first_finish.set()
        for t in (t1, t2, t3):
            t.join(5.0)
            assert not t.is_alive()
    finally:
        allow_first_finish.set()
        stop_watcher.set()
        watcher_thread.join(3.0)

    assert codes == [0, 0, 0]
    assert collections == 2
    assert list(req_dir.iterdir()) == []


def test_two_collectors_never_run_together_and_lock_wait_is_bounded(
    waits: Waits, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    waits.poll()
    monkeypatch.setattr(time, "time", REAL_TIME)

    active = 0
    max_active = 0
    first_in = threading.Event()
    release_first = threading.Event()
    guard = threading.Lock()

    def guarded_search(_reviewer: str, _token: str) -> Requests:
        nonlocal active, max_active
        with guard:
            active += 1
            max_active = max(max_active, active)
        try:
            first_in.set()
            release_first.wait(3.0)
            return Requests(())
        finally:
            with guard:
                active -= 1

    monkeypatch.setattr(_cmd_poll, "review_requests", guarded_search)
    bind_direct(waits, {})
    poll_cfg = str(waits.fleet.root / "poll.toml")
    state_dir = str(waits.fleet.state)

    t1 = threading.Thread(
        target=lambda: main(["waiting", "collect", "--config", poll_cfg, "--state-dir", state_dir])
    )
    t2 = threading.Thread(
        target=lambda: main(["waiting", "collect", "--config", poll_cfg, "--state-dir", state_dir])
    )
    t1.start()
    assert first_in.wait(3.0)
    t2.start()
    time.sleep(0.05)
    release_first.set()
    t1.join(3.0)
    t2.join(3.0)
    assert max_active == 1

    # Bounded wait returns busy when collector lock stays held.
    monkeypatch.setattr(waiting, "COLLECT_LOCK_WAIT", 0.05)
    with alerts_lock(waits.fleet.state / waiting.COLLECT_LOCK):
        code, said = collect_cmd(waits, capsys)
    assert code == 0
    assert said["status"] == "busy"


def test_failed_collection_leaves_no_request_behind_and_clears_stale_requests(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    req_dir = waiting.ensure_requests_dir(waits.fleet.state)
    stale = req_dir / "old-leftover.req"
    stale.write_text("")
    os.utime(stale, (NOW - 500, NOW - 500))
    fresh = req_dir / "recent-leftover.req"
    fresh.write_text("")
    os.utime(fresh, (NOW - 10, NOW - 10))
    req_path = waiting.write_request(req_dir, NOW)
    assert not stale.exists()
    assert fresh.exists()
    assert req_path.exists()

    bad_cfg = waits.fleet.root / "bad-poll.toml"
    bad_cfg.write_text("not valid toml =\n")
    code, said = collect_cmd(waits, capsys, config=bad_cfg)
    assert code == 1
    assert said["event"] == "waiting-collect"
    assert said["status"] == "error"
    assert not req_path.exists()
    assert list(req_dir.iterdir()) == []

    req_path2 = waiting.write_request(req_dir, NOW)
    code, said = collect_cmd(waits, capsys, config=waits.fleet.root / "missing.toml")
    assert code == 1
    assert said["status"] == "refused"
    assert said["reason"] == "not-configured"
    assert not req_path2.exists()
    assert list(req_dir.iterdir()) == []


def test_refresh_pending_refused_error_and_argument_errors(
    waits: Waits, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(waiting, "PICKUP_TIMEOUT", 0.08)
    monkeypatch.setattr(waiting, "REFRESH_TIMEOUT", 0.2)
    monkeypatch.setattr(waiting, "REFRESH_POLL", 0.01)

    code, said = refresh_cmd(waits, capsys)
    assert code == 1
    assert said["event"] == "waiting-refresh"
    assert said["status"] == "pending"
    assert said["reason"] == "not-picked-up"
    assert list((waits.fleet.state / waiting.REQUESTS_DIR).iterdir()) == []

    with alerts_lock(waits.fleet.state / waiting.COLLECT_LOCK):
        code, said = refresh_cmd(waits, capsys)
    assert code == 1
    assert said["status"] == "pending"
    assert said["reason"] == "still-running"
    assert len(list((waits.fleet.state / waiting.REQUESTS_DIR).iterdir())) == 1

    code, said = refresh_cmd(waits, capsys, config=waits.fleet.root / "missing.toml")
    assert code == 1
    assert said["status"] == "refused"
    assert said["reason"] == "not-configured"

    bad_cfg = waits.fleet.root / "bad.toml"
    bad_cfg.write_text("bad =\n")
    code, said = refresh_cmd(waits, capsys, config=bad_cfg)
    assert code == 1
    assert said["status"] == "error"
    assert "error" in said

    for argv in (
        ["waiting", "refresh", "--as-clock", "--state-dir", str(waits.fleet.state)],
        ["waiting", "collect", "--as-clock", "--config", str(waits.fleet.root / "poll.toml")],
    ):
        assert main(argv) == 1

    with pytest.raises(SystemExit) as exc:
        main(["waiting", "refresh", "--bogus"])
    assert exc.value.code == 2


def test_github_failure_during_refresh_still_returns_refreshed_with_problems(
    waits: Waits, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    waits.answer = Requests((requested(30, ago=HOUR),))
    waits.poll()
    waits.answer = Unreachable("github down")
    bind_direct(waits, {"o/project": Unreachable("github down")})

    monkeypatch.setattr(waiting, "REFRESH_POLL", 0.01)
    poll_cfg = waits.fleet.root / "poll.toml"
    req_dir = waiting.ensure_requests_dir(waits.fleet.state)

    def serve_once() -> None:
        deadline = time.monotonic() + 2.0
        while not any(req_dir.iterdir()) and time.monotonic() < deadline:
            time.sleep(0.01)
        main(
            [
                "waiting",
                "collect",
                "--config",
                str(poll_cfg),
                "--state-dir",
                str(waits.fleet.state),
            ]
        )

    worker = threading.Thread(target=serve_once)
    worker.start()
    capsys.readouterr()
    waits.patch.setattr(time, "time", lambda: float(NOW + 10))
    code = main(
        ["waiting", "refresh", "--config", str(poll_cfg), "--state-dir", str(waits.fleet.state)]
    )
    worker.join(3.0)
    waits.patch.setattr(time, "time", lambda: float(waits.clock))
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    said = next(line for line in lines if line["event"] == "waiting-refresh")

    assert code == 0
    assert said["event"] == "waiting-refresh"
    assert said["status"] == "refreshed"
    assert said["refreshed_at"] == utc(NOW + 10)
    assert said["complete"] is False
    assert waiting.SEARCH_FAILED in said["problems"]
    assert waiting.PULLS_PARTIAL in said["problems"]


def test_waiting_lock_not_held_during_repo_reads_so_snooze_succeeds(
    waits: Waits, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits.fleet.tasks(task(1, who="lead", tags=("for-keeper",)))
    waits.answer = Requests((requested(30, ago=HOUR),))
    waits.poll()
    monkeypatch.setattr(time, "time", lambda: float(NOW + 10))

    in_repo_read = threading.Event()
    release_repo_read = threading.Event()

    def slow_repo(*_a: object, **_kw: object) -> poll.Snapshot:
        in_repo_read.set()
        release_repo_read.wait(3.0)
        return listed_snap(open_pull(30, requested_users=("keeper",)))

    monkeypatch.setattr(_cmd_poll, "fetch", slow_repo)

    poll_cfg = str(waits.fleet.root / "poll.toml")
    state_dir = str(waits.fleet.state)
    collect_thread = threading.Thread(
        target=lambda: main(["waiting", "collect", "--config", poll_cfg, "--state-dir", state_dir])
    )
    collect_thread.start()
    assert in_repo_read.wait(3.0)
    try:
        code = main(
            [
                "waiting",
                "snooze",
                "P-1",
                "--until",
                utc(NOW + DAY),
                "--config",
                poll_cfg,
                "--state-dir",
                state_dir,
            ]
        )
        assert code == 0
    finally:
        release_repo_read.set()
        collect_thread.join(3.0)


def test_collect_ends_snoozes_by_poll_rules_and_keeps_waiting_json_rollback_safe(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.answer = Requests((requested(30, ago=DAY),))
    waits.fleet.tasks(task(1, who="lead", tags=("for-keeper",)))
    waits.poll()
    assert snooze_cmd(waits, capsys, "o/project#30", utc(NOW + DAY))[0] == 0
    assert snooze_cmd(waits, capsys, "P-1", utc(NOW + 60))[0] == 0

    waits.answer = Requests(())
    bind_direct(waits, {"o/project": listed_snap()})
    code, said = collect_cmd(waits, capsys, at=NOW + 60)
    assert code == 0
    assert said["complete"] is True
    assert not (waits.fleet.state / waiting.SNOOZES).exists()
    ended = {
        (e["key"], e["reason"])
        for e in history_events(waits.fleet.state)
        if e.get("event") == "waiting-snooze" and e.get("status") == "ended"
    }
    assert ended == {("o/project#30", "left"), ("P-1", "expired")}

    # Simulated previous build reads waiting.json ignoring unknown top-level members.
    raw = json.loads((waits.fleet.state / waiting.NAME).read_text(encoding="utf-8"))
    assert raw["version"] == waiting.VERSION
    assert isinstance(raw["maintainer"], str)
    for part_name in ("search", "listed", "tasks"):
        assert isinstance(waiting.part_from(raw[part_name]), waiting.Part)


def test_incomplete_collect_does_not_end_pull_snoozes_and_refresh_reports_collector_death(
    waits: Waits, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    waits.answer = Requests((requested(30, ago=DAY),))
    waits.poll()
    assert snooze_cmd(waits, capsys, "o/project#30", utc(NOW + DAY))[0] == 0

    waits.answer = Requests(())
    bind_direct(waits, {"o/project": Unreachable("timeout")})
    code, said = collect_cmd(waits, capsys, at=NOW + 30)
    assert code == 0
    assert said["complete"] is False
    assert {s.key for s in waiting.load_snoozes(waits.fleet.state / waiting.SNOOZES)} == {
        "o/project#30"
    }

    monkeypatch.setattr(waiting, "REFRESH_POLL", 0.01)
    monkeypatch.setattr(waiting, "REFRESH_TIMEOUT", 2.0)
    req_dir = waiting.ensure_requests_dir(waits.fleet.state)

    def dying_collector() -> None:
        deadline = time.monotonic() + 1.0
        while not any(req_dir.iterdir()) and time.monotonic() < deadline:
            time.sleep(0.01)
        waiting.drain_requests(req_dir)

    t = threading.Thread(target=dying_collector)
    t.start()
    code, said = refresh_cmd(waits, capsys, at=NOW + 40)
    t.join(2.0)
    assert code == 1
    assert said["status"] == "error"
    assert "error" in said


def test_poll_and_collect_give_the_same_items_for_same_github_state(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.patch.setattr(_cmd_poll, "store_pull_list", REAL_STORE_PULL_LIST)
    snap = listed_snap(
        open_pull(10, author="dev", title="Dev waiting"),
        open_pull(
            11,
            author="dev",
            title="Dev approved",
            reviews=(poll.Review("keeper", "APPROVED", "a" * 40),),
        ),
        open_pull(12, author="dev", title="Dev red", checks="FAILURE"),
        open_pull(40, author="contrib", title="Ext named", requested_users=("keeper",)),
        open_pull(41, author="contrib", title="Team req"),
    )
    search_hits = Requests(
        (
            requested(40, ago=HOUR, repo="o/project"),
            requested(41, ago=None, repo="o/project"),
        )
    )
    waits.answer = search_hits
    waits.fleet.tasks(task(1, who="lead", tags=("for-keeper",)))

    # First run a full poll --apply round against this GitHub state.
    bind_direct(waits, {"o/project": snap, "o/other": listed_snap()})
    waits.patch.setattr(time, "time", lambda: float(NOW))
    poll_cfg = waits.fleet.root / "poll.toml"
    assert (
        main(["poll", "--apply", "--config", str(poll_cfg), "--state-dir", str(waits.fleet.state)])
        == 0
    )
    poll_doc = waits.shown(capsys, at=NOW)
    assert poll_doc["complete"] is True

    # Now run collect against the exact same GitHub state (with same poll.json & pulls.json).
    code, said = collect_cmd(waits, capsys, at=NOW + 5)
    assert code == 0
    assert said["complete"] is True
    collect_doc = waits.shown(capsys, at=NOW + 5)
    assert collect_doc["items"] == poll_doc["items"]
    assert keys(collect_doc) == ["o/project#40", "P-1", "o/project#10", "o/project#41"]


def test_review_asked_again_after_refresh_shows_up_at_once(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    for_keeper = pull_list.Waiting("maintainer", "keeper")
    waits.fleet.pulls(pull(10, "Dev PR", waiting_for=for_keeper))
    waits.answer = Requests((requested(40, ago=HOUR, repo="o/project"),))
    waits.poll(at=NOW)
    assert keys(waits.shown(capsys)) == ["o/project#40", "o/project#10"]

    # Refresh after approving both: both leave and enter gone (o/project read at NOW + 15).
    approved = listed_snap(
        open_pull(10, author="dev", reviews=(poll.Review("keeper", "APPROVED", "a" * 40),)),
        open_pull(40, author="contrib", reviews=(poll.Review("keeper", "APPROVED", "a" * 40),)),
    )
    waits.answer = Requests(())
    bind_direct(waits, {"o/project": approved})
    assert collect_cmd(waits, capsys, at=NOW + 15)[0] == 0
    assert keys(waits.shown(capsys, at=NOW + 15)) == []
    stored = waiting.load(waits.fleet.state / waiting.NAME)
    assert stored is not None
    assert set(stored.gone) == {"o/project#10", "o/project#40"}

    # Review asked for again on #40 at NOW + 25: search returns #40, triggering direct read
    # which confirms keeper is requested again, so #40 shows up at once.
    waits.answer = Requests((requested(40, ago=-25, repo="o/project"),))
    bind_direct(
        waits,
        {
            "o/project": listed_snap(
                open_pull(10, author="dev", reviews=(poll.Review("keeper", "APPROVED", "a" * 40),)),
                open_pull(
                    40,
                    author="contrib",
                    requested_users=("keeper",),
                    reviews=(poll.Review("keeper", "APPROVED", "a" * 40),),
                ),
            )
        },
    )
    assert collect_cmd(waits, capsys, at=NOW + 30)[0] == 0
    assert keys(waits.shown(capsys, at=NOW + 30)) == ["o/project#40"]

    # Now #10 gets a new commit on head while #40 is re-requested on the same commit;
    # o/project IS read directly (because #40 is on the list) and both show up at once,
    # clearing both gone marks.
    reasked = listed_snap(
        open_pull(
            10,
            author="dev",
            head="b" * 40,
            reviews=(poll.Review("keeper", "APPROVED", "a" * 40),),
        ),
        open_pull(
            40,
            author="contrib",
            requested_users=("keeper",),
            reviews=(poll.Review("keeper", "APPROVED", "a" * 40),),
        ),
    )
    bind_direct(waits, {"o/project": reasked})
    assert collect_cmd(waits, capsys, at=NOW + 40)[0] == 0
    assert keys(waits.shown(capsys, at=NOW + 40)) == ["o/project#40", "o/project#10"]
    stored_after = waiting.load(waits.fleet.state / waiting.NAME)
    assert stored_after is not None
    assert stored_after.gone == {}


def test_poll_apply_reports_waiting_error_and_continues_if_requests_dir_is_symlink(
    waits: Waits, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    waits.patch.setattr(_cmd_poll, "store_pull_list", REAL_STORE_PULL_LIST)
    target = tmp_path / "elsewhere"
    target.mkdir()
    waits.fleet.state.mkdir(parents=True, exist_ok=True)
    (waits.fleet.state / waiting.REQUESTS_DIR).symlink_to(target)
    bind_direct(waits, {"o/project": listed_snap(open_pull(10)), "o/other": listed_snap()})
    waits.patch.setattr(time, "time", lambda: float(NOW))

    capsys.readouterr()
    code = main(
        [
            "poll",
            "--apply",
            "--config",
            str(waits.fleet.root / "poll.toml"),
            "--state-dir",
            str(waits.fleet.state),
        ]
    )
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert code == 1
    assert any(e.get("event") == "poll" and e.get("status") == "waiting-error" for e in events), (
        events
    )
    # The rest of the poll still ran and updated pulls.json and waiting.json.
    assert (waits.fleet.state / pull_list.NAME).exists()
    assert keys(waits.shown(capsys, at=NOW)) == ["o/project#10"]


def test_default_paths_refresh_without_as_clock_meets_collect_with_as_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    cfg_dir = home / ".config/slimemold"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "poll.toml").write_text(
        'dev = "dev"\n'
        'review = "rev"\n'
        'maintainer = "keeper"\n'
        'alerts_room = "alerts"\n'
        '[reviewers]\nlead = ["rev"]\n'
        '[repo."o/project"]\nlead = "lead"\nreview = "maintainer"\n'
    )
    state_dir = home / ".local/state/slimemold/clock"
    req_dir = waiting.ensure_requests_dir(state_dir)

    monkeypatch.setattr(service_policy, "service_home", lambda: home)
    monkeypatch.setattr(clock_install, "discover", lambda _home, _uid: None)
    for var in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "ANTIGRAVITY_HOME"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GH_TOKEN", "fake-token")
    monkeypatch.setattr(_cmd_poll, "review_requests", lambda _r, _t: Requests(()))
    monkeypatch.setattr(_cmd_poll, "fetch", lambda _s, _t, **_: listed_snap())
    monkeypatch.setattr(waiting, "REFRESH_POLL", 0.01)
    monkeypatch.setattr(waiting, "PICKUP_TIMEOUT", 2.0)
    monkeypatch.setattr(waiting, "REFRESH_TIMEOUT", 4.0)

    def serve_as_clock() -> None:
        deadline = time.monotonic() + 2.0
        while not any(req_dir.iterdir()) and time.monotonic() < deadline:
            time.sleep(0.01)
        main(["waiting", "collect", "--as-clock"])

    worker = threading.Thread(target=serve_as_clock)
    worker.start()
    capsys.readouterr()
    code = main(["waiting", "refresh"])
    worker.join(3.0)

    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    ref = next(line for line in lines if line["event"] == "waiting-refresh")
    col = next(line for line in lines if line["event"] == "waiting-collect")
    assert code == 0
    assert ref["status"] == "refreshed"
    assert col["status"] == "collected"
    assert (state_dir / waiting.NAME).exists()
    assert list(req_dir.iterdir()) == []


def test_has_listing_false_fallback_keeps_gone_and_marks_incomplete(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    for_keeper = pull_list.Waiting("maintainer", "keeper")
    waits.fleet.pulls(pull(10, "Merged PR", waiting_for=for_keeper))
    waits.poll(at=NOW)
    bind_direct(waits, {"o/project": listed_snap()})
    assert collect_cmd(waits, capsys, at=NOW + 10)[0] == 0
    assert keys(waits.shown(capsys, at=NOW + 10)) == []

    # Simulate github.fetch falling back to has_listing=False; stale pulls.json must not
    # clear gone or report complete=True.
    fallback = poll.Snapshot("m" * 40, "SUCCESS", None, (), (), has_listing=False)
    waits.answer = Requests((requested(10, ago=HOUR, repo="o/project"),))
    bind_direct(waits, {"o/project": fallback})
    code, said = collect_cmd(waits, capsys, at=NOW + 20)
    assert code == 0
    assert said["complete"] is False
    assert waiting.PULLS_PARTIAL in said["problems"]
    assert keys(waits.shown(capsys, at=NOW + 20)) == []
    stored = waiting.load(waits.fleet.state / waiting.NAME)
    assert stored is not None
    assert "o/project#10" in stored.gone


def test_older_collector_snapshot_does_not_overwrite_newer_poll(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    for_keeper = pull_list.Waiting("maintainer", "keeper")
    waits.fleet.pulls(pull(10, "Old PR", waiting_for=for_keeper))
    waits.poll(at=NOW)

    # During collect's direct read (at NOW + 10), an overlapping poll saves a newer pulls.json
    # (read_at = NOW + 20) where #10 is merged and #20 is waiting.
    def fetch_during_overlap(_slug: str, _token: str, **_: object) -> poll.Snapshot:
        pull_list.save(
            waits.fleet.state / pull_list.NAME,
            {
                "o/project": pull_list.Entry(
                    NOW + 20, True, (pull(20, "New PR", waiting_for=for_keeper),)
                ),
                "o/other": pull_list.Entry(NOW + 20, True, ()),
            },
            "dev",
            None,
        )
        return listed_snap(open_pull(10, author="dev", title="Old PR"))

    waits.patch.setattr(_cmd_poll, "fetch", fetch_during_overlap)
    code, said = collect_cmd(waits, capsys, at=NOW + 10)
    assert code == 0
    assert said["complete"] is True
    assert keys(waits.shown(capsys, at=NOW + 20)) == ["o/project#20"]


def test_returning_team_request_in_repo_with_only_gone_pr_is_reread_and_shown(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.answer = Requests((requested(41, ago=None, repo="o/project"),))
    waits.poll(at=NOW)
    assert keys(waits.shown(capsys)) == ["o/project#41"]

    # Approve #41 -> o/project has no items left on the list; #41 enters gone.
    approved = listed_snap(
        open_pull(41, author="contrib", reviews=(poll.Review("keeper", "APPROVED", "a" * 40),))
    )
    waits.answer = Requests(())
    bind_direct(waits, {"o/project": approved})
    assert collect_cmd(waits, capsys, at=NOW + 10)[0] == 0
    assert keys(waits.shown(capsys, at=NOW + 10)) == []

    # Team review requested again after a new commit (since=None); search returns #41,
    # triggering a direct read of o/project so #41 shows up at once.
    waits.answer = Requests((requested(41, ago=None, repo="o/project"),))
    reread: list[str] = []
    bind_direct(
        waits,
        {
            "o/project": listed_snap(
                open_pull(
                    41,
                    author="contrib",
                    head="b" * 40,
                    reviews=(poll.Review("keeper", "APPROVED", "a" * 40),),
                )
            )
        },
        recorded=reread,
    )
    assert collect_cmd(waits, capsys, at=NOW + 20)[0] == 0
    assert reread == ["o/project"]
    assert keys(waits.shown(capsys, at=NOW + 20)) == ["o/project#41"]


def test_waiting_lock_not_held_during_search_so_snooze_succeeds(
    waits: Waits, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits.fleet.tasks(task(1, who="lead", tags=("for-keeper",)))
    waits.poll()
    monkeypatch.setattr(time, "time", lambda: float(NOW + 10))

    in_search = threading.Event()
    release_search = threading.Event()

    def slow_search(_reviewer: str, _token: str) -> Requests:
        in_search.set()
        release_search.wait(3.0)
        return Requests(())

    monkeypatch.setattr(_cmd_poll, "review_requests", slow_search)
    poll_cfg = str(waits.fleet.root / "poll.toml")
    state_dir = str(waits.fleet.state)
    collect_thread = threading.Thread(
        target=lambda: main(["waiting", "collect", "--config", poll_cfg, "--state-dir", state_dir])
    )
    collect_thread.start()
    assert in_search.wait(3.0)
    try:
        code = main(
            [
                "waiting",
                "snooze",
                "P-1",
                "--until",
                utc(NOW + DAY),
                "--config",
                poll_cfg,
                "--state-dir",
                state_dir,
            ]
        )
        assert code == 0
    finally:
        release_search.set()
        collect_thread.join(3.0)
    assert {s.key for s in waiting.load_snoozes(waits.fleet.state / waiting.SNOOZES)} == {"P-1"}


def test_requests_dir_repairs_mode_and_rejects_symlinks_and_non_finite_collected_at(
    waits: Waits, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    req_dir = waiting.ensure_requests_dir(waits.fleet.state)
    os.chmod(req_dir, 0o755)  # noqa: S103
    waiting.ensure_requests_dir(waits.fleet.state)
    assert stat.S_IMODE(req_dir.stat().st_mode) == 0o700

    # Replace waiting-requests with a symlink: refresh and collect both return JSON error.
    req_dir.rmdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    req_dir.symlink_to(elsewhere)
    code, said = refresh_cmd(waits, capsys)
    assert code == 1
    assert said["event"] == "waiting-refresh"
    assert said["status"] == "error"
    code, said = collect_cmd(waits, capsys)
    assert code == 1
    assert said["event"] == "waiting-collect"
    assert said["status"] == "error"

    # Non-finite or boolean float timestamps fail closed in waiting.load.
    bad_json = waits.fleet.state / waiting.NAME
    for field_name, bad_val in (
        ("collected_at", "NaN"),
        ("search_started_at", "Infinity"),
        ("tasks_started_at", "true"),
    ):
        bad_json.write_text(
            '{"version":1,"maintainer":"keeper",'
            '"search":{"items":[],"read_at":null,"problems":[]},'
            '"listed":{"items":[],"read_at":null,"problems":[]},'
            '"tasks":{"items":[],"read_at":null,"problems":[]},'
            f'"{field_name}":{bad_val}}}\n'
        )
        with pytest.raises(ValueError):
            waiting.load(bad_json)


SAME_ITEM_CASES: dict[str, dict[str, Any]] = {
    "ext-failed": {"author": "contrib", "checks": "FAILURE", "requested_users": ("keeper",)},
    "ext-running": {"author": "contrib", "checks": "PENDING", "requested_users": ("keeper",)},
    "ext-draft": {"author": "contrib", "draft": True, "requested_users": ("keeper",)},
    "ext-conflict": {
        "author": "contrib",
        "mergeable": "CONFLICTING",
        "requested_users": ("keeper",),
    },
    "ext-nochecks": {"author": "contrib", "checks": None, "requested_users": ("keeper",)},
    "ext-commented": {
        "author": "contrib",
        "requested_users": ("keeper",),
        "reviews": (poll.Review("keeper", "COMMENTED", "a" * 40),),
    },
    "ext-reasked": {
        "author": "contrib",
        "requested_users": ("keeper",),
        "reviews": (poll.Review("keeper", "APPROVED", "a" * 40),),
    },
    "ext-team-failed": {"author": "contrib", "checks": "FAILURE"},
    "dev-failed": {"author": "dev", "checks": "FAILURE", "requested_users": ("keeper",)},
    "dev-running": {"author": "dev", "checks": "PENDING", "requested_users": ("keeper",)},
    "dev-conflict": {"author": "dev", "mergeable": "CONFLICTING", "requested_users": ("keeper",)},
    "dev-draft": {"author": "dev", "draft": True, "requested_users": ("keeper",)},
    "dev-reasked": {
        "author": "dev",
        "requested_users": ("keeper",),
        "reviews": (poll.Review("keeper", "APPROVED", "a" * 40),),
    },
    "dev-incomplete": {"author": "dev", "complete": False, "requested_users": ("keeper",)},
    "ext-incomplete": {"author": "contrib", "complete": False, "requested_users": ("keeper",)},
}


@pytest.mark.parametrize("name", SAME_ITEM_CASES)
def test_poll_and_collect_agree_across_pull_request_kinds(
    name: str, waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.patch.setattr(_cmd_poll, "store_pull_list", REAL_STORE_PULL_LIST)
    case = SAME_ITEM_CASES[name]
    snap = listed_snap(open_pull(40, **case), open_pull(10, author="dev"))
    waits.answer = Requests(
        (
            replace(
                requested(40, ago=HOUR, repo="o/project"),
                draft=case.get("draft", False),
                checks=case.get("checks", "SUCCESS"),
            ),
        )
    )
    bind_direct(waits, {"o/project": snap, "o/other": listed_snap()})
    waits.patch.setattr(time, "time", lambda: float(NOW))
    poll_cfg = str(waits.fleet.root / "poll.toml")
    assert (
        main(["poll", "--apply", "--config", poll_cfg, "--state-dir", str(waits.fleet.state)]) == 0
    )
    from_poll = waits.shown(capsys, at=NOW)
    assert collect_cmd(waits, capsys, at=NOW + 5)[0] == 0
    from_collect = waits.shown(capsys, at=NOW + 5)
    assert from_poll["items"] == from_collect["items"], (name, keys(from_poll), keys(from_collect))


def test_newer_task_snapshot_survives_old_poll(
    waits: Waits, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    waits.fleet.tasks(task(1, who="lead", tags=("for-keeper",)))
    waits.poll()
    read = waiting.read_tasks

    def overlap(*args: Any) -> waiting.TaskRead:
        old = read(*args)
        monkeypatch.setattr(waiting, "read_tasks", read)
        waits.fleet.tasks(task(2, who="lead", tags=("for-keeper",)))
        bind_direct(waits, {})
        assert collect_cmd(waits, capsys, at=NOW + 20)[0] == 0
        assert keys(waits.shown(capsys, at=NOW + 20)) == ["P-2"]
        waits.clock = NOW + 21
        return old

    monkeypatch.setattr(waiting, "read_tasks", overlap)
    waits.poll(at=NOW + 10)
    shown = waits.shown(capsys, at=NOW + 21)
    assert keys(shown) == ["P-2"]
    assert shown["complete"] is True


def test_newer_search_snapshot_survives_old_poll(
    waits: Waits, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    waits.answer = Requests((requested(40, ago=HOUR, repo="other/unwatched"),))
    waits.poll()

    def overlap(reviewer: str, token: str) -> Requests:
        old = waits.search(reviewer, token)
        monkeypatch.setattr(_cmd_poll, "review_requests", waits.search)
        waits.answer = Requests((requested(41, ago=HOUR, repo="other/unwatched"),))
        bind_direct(waits, {})
        assert collect_cmd(waits, capsys, at=NOW + 20)[0] == 0
        assert keys(waits.shown(capsys, at=NOW + 20)) == ["other/unwatched#41"]
        waits.clock = NOW + 21
        return old

    monkeypatch.setattr(_cmd_poll, "review_requests", overlap)
    waits.poll(at=NOW + 10)
    shown = waits.shown(capsys, at=NOW + 21)
    assert keys(shown) == ["other/unwatched#41"]
    assert shown["complete"] is True


def test_failed_older_search_and_task_reads_do_not_clobber_newer_results(
    waits: Waits, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    waits.answer = Requests((requested(40, ago=HOUR, repo="other/unwatched"),))
    waits.fleet.tasks(task(1, who="lead", tags=("for-keeper",)))
    waits.poll()
    real_tasks = waiting.read_tasks

    def fail_old_search(_reviewer: str, _token: str) -> Requests:
        monkeypatch.setattr(_cmd_poll, "review_requests", waits.search)
        waits.answer = Requests((requested(42, ago=HOUR, repo="other/unwatched"),))
        waits.fleet.tasks(task(2, who="lead", tags=("for-keeper",)))
        bind_direct(waits, {})
        assert collect_cmd(waits, capsys, at=NOW + 20)[0] == 0
        monkeypatch.setattr(waiting, "read_tasks", fail_old_tasks)
        raise Unreachable("older search failed")

    def fail_old_tasks(_dir: Path, _env: Any, now: int) -> waiting.TaskRead:
        monkeypatch.setattr(waiting, "read_tasks", real_tasks)
        waits.clock = NOW + 21
        return waiting.TaskRead(now, failed=True)

    monkeypatch.setattr(_cmd_poll, "review_requests", fail_old_search)
    waits.poll(at=NOW + 10)
    shown = waits.shown(capsys, at=NOW + 21)
    assert keys(shown) == ["other/unwatched#42", "P-2"]
    assert shown["complete"] is True
    assert shown["problems"] == []


def test_later_starter_saving_last_wins_for_search_tasks_and_collected_at_monotonic(
    waits: Waits, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    waits.answer = Requests((requested(40, ago=HOUR, repo="other/unwatched"),))
    waits.fleet.tasks(task(1, who="lead", tags=("for-keeper",)))
    waits.poll(at=NOW)
    real_tasks = waiting.read_tasks

    # Later starter (NOW + 20) starts reading, meanwhile an earlier starter (NOW + 10) saves first.
    def search_overlap(reviewer: str, token: str) -> Requests:
        newer = waits.search(reviewer, token)
        monkeypatch.setattr(_cmd_poll, "review_requests", waits.search)
        waits.answer = Requests((requested(40, ago=HOUR, repo="other/unwatched"),))
        waits.fleet.tasks(task(1, who="lead", tags=("for-keeper",)))
        monkeypatch.setattr(time, "time", lambda: float(NOW + 10))
        waits.poll(at=NOW + 10)
        mid = waiting.load(waits.fleet.state / waiting.NAME)
        assert mid is not None
        assert mid.search_started_at == float(NOW + 10)
        assert mid.tasks_started_at == float(NOW + 10)
        monkeypatch.setattr(time, "time", lambda: float(NOW + 20))
        return newer

    def task_overlap(*args: Any) -> waiting.TaskRead:
        monkeypatch.setattr(waiting, "read_tasks", real_tasks)
        waits.fleet.tasks(task(2, who="lead", tags=("for-keeper",)))
        return real_tasks(*args)

    waits.answer = Requests((requested(43, ago=HOUR, repo="other/unwatched"),))
    monkeypatch.setattr(_cmd_poll, "review_requests", search_overlap)
    monkeypatch.setattr(waiting, "read_tasks", task_overlap)
    bind_direct(waits, {})
    assert collect_cmd(waits, capsys, at=NOW + 20)[0] == 0
    shown = waits.shown(capsys, at=NOW + 21)
    assert keys(shown) == ["other/unwatched#43", "P-2"]
    stored = waiting.load(waits.fleet.state / waiting.NAME)
    assert stored is not None
    assert stored.collected_at == float(NOW + 20)
    assert stored.search_started_at == float(NOW + 20)
    assert stored.tasks_started_at == float(NOW + 20)

    # Same-timestamp tie (NOW + 20 == NOW + 20) still lets the new task and search read win.
    waits.fleet.tasks(task(3, who="lead", tags=("for-keeper",)))
    waits.answer = Requests((requested(44, ago=HOUR, repo="other/unwatched"),))
    assert collect_cmd(waits, capsys, at=NOW + 20)[0] == 0
    assert keys(waits.shown(capsys, at=NOW + 21)) == ["other/unwatched#44", "P-3"]

    # An older collect (started_at = NOW + 15) saving later (at NOW + 21) never moves
    # collected_at backwards.
    def advance_clock_before_save(reviewer: str, token: str) -> Requests:
        monkeypatch.setattr(_cmd_poll, "review_requests", waits.search)
        monkeypatch.setattr(time, "time", lambda: float(NOW + 21))
        return waits.search(reviewer, token)

    monkeypatch.setattr(_cmd_poll, "review_requests", advance_clock_before_save)
    assert collect_cmd(waits, capsys, at=NOW + 15)[0] == 0
    stored_after = waiting.load(waits.fleet.state / waiting.NAME)
    assert stored_after is not None
    assert stored_after.collected_at == float(NOW + 20)


def test_same_second_older_collector_snapshot_does_not_overwrite_newer_poll(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    for_keeper = pull_list.Waiting("maintainer", "keeper")
    waits.fleet.pulls(pull(10, "Old PR", waiting_for=for_keeper))
    waits.poll(at=NOW)

    # During collect's direct read (at NOW + 10), an overlapping poll saves a newer pulls.json
    # in the same second (read_at = NOW + 10) where #10 is merged and #20 is waiting.
    def fetch_during_overlap(_slug: str, _token: str, **_: object) -> poll.Snapshot:
        pull_list.save(
            waits.fleet.state / pull_list.NAME,
            {
                "o/project": pull_list.Entry(
                    NOW + 10, True, (pull(20, "New PR", waiting_for=for_keeper),)
                ),
                "o/other": pull_list.Entry(NOW + 10, True, ()),
            },
            "dev",
            None,
        )
        return listed_snap(open_pull(10, author="dev", title="Old PR"))

    waits.patch.setattr(_cmd_poll, "fetch", fetch_during_overlap)
    code, said = collect_cmd(waits, capsys, at=NOW + 10)
    assert code == 0
    assert said["complete"] is True
    assert keys(waits.shown(capsys, at=NOW + 10)) == ["o/project#20"]


def test_same_second_unchanged_pulls_entry_lets_direct_read_win(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    for_keeper = pull_list.Waiting("maintainer", "keeper")
    pull_list.save(
        waits.fleet.state / pull_list.NAME,
        {
            "o/project": pull_list.Entry(
                NOW + 10, True, (pull(10, "Merged PR", waiting_for=for_keeper),)
            ),
            "o/other": pull_list.Entry(NOW + 10, True, ()),
        },
        "dev",
        None,
    )
    waits.poll(at=NOW + 10)
    assert keys(waits.shown(capsys, at=NOW + 10)) == ["o/project#10"]

    # Same second (NOW + 10) and pulls.json did NOT change during the direct read:
    # the direct read wins and removes merged #10.
    bind_direct(waits, {"o/project": listed_snap()})
    code, said = collect_cmd(waits, capsys, at=NOW + 10)
    assert code == 0
    assert said["complete"] is True
    assert keys(waits.shown(capsys, at=NOW + 10)) == []


@pytest.mark.parametrize(("poll_at", "direct_at"), [(11, 14), (10.2, 10.8)])
def test_direct_read_after_a_kept_newer_search_still_drops_the_merged_one(
    waits: Waits,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    poll_at: float,
    direct_at: float,
) -> None:
    waits.answer = Requests((requested(10, ago=HOUR, repo="o/project"),))
    waits.poll(at=NOW)
    assert keys(waits.shown(capsys, at=NOW)) == ["o/project#10"]

    def overlap(reviewer: str, token: str) -> Requests:
        old = waits.search(reviewer, token)
        monkeypatch.setattr(_cmd_poll, "review_requests", waits.search)
        monkeypatch.setattr(time, "time", lambda: NOW + poll_at)
        waits.poll(at=int(NOW + poll_at))
        monkeypatch.setattr(time, "time", lambda: NOW + direct_at)
        return old

    bind_direct(waits, {"o/project": listed_snap()})
    monkeypatch.setattr(_cmd_poll, "review_requests", overlap)
    code, said = collect_cmd(waits, capsys, at=NOW + 10)
    assert code == 0
    assert said["status"] == "collected"
    assert keys(waits.shown(capsys, at=NOW + 15)) == []


def test_a_start_from_the_future_does_not_block_later_reads(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    waits.answer = Requests((requested(40, ago=HOUR, repo="other/unwatched"),))
    waits.fleet.tasks(task(1, who="lead", tags=("for-keeper",)))
    bind_direct(waits, {})
    assert collect_cmd(waits, capsys, at=NOW + HOUR)[0] == 0

    waits.answer = Requests((requested(41, ago=HOUR, repo="other/unwatched"),))
    waits.fleet.tasks(task(2, who="lead", tags=("for-keeper",)))
    assert collect_cmd(waits, capsys, at=NOW)[0] == 0
    assert keys(waits.shown(capsys, at=NOW + 1)) == ["other/unwatched#41", "P-2"]
    stored = waiting.load(waits.fleet.state / waiting.NAME)
    assert stored is not None
    assert stored.collected_at == float(NOW)
    assert stored.search_started_at == float(NOW)
    assert stored.tasks_started_at == float(NOW)


def test_a_failed_task_read_that_started_later_keeps_the_newest_saved_tasks(
    waits: Waits, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    waits.fleet.tasks(task(1, who="lead", tags=("for-keeper",)))
    waits.poll()
    real_tasks = waiting.read_tasks

    def overlap(reviewer: str, token: str) -> Requests:
        monkeypatch.setattr(_cmd_poll, "review_requests", waits.search)
        waits.fleet.tasks(task(2, who="lead", tags=("for-keeper",)))
        bind_direct(waits, {})
        assert collect_cmd(waits, capsys, at=NOW + 20)[0] == 0
        monkeypatch.setattr(waiting, "read_tasks", failing)
        waits.clock = NOW + 21
        return waits.search(reviewer, token)

    def failing(_dir: Path, _env: Any, now: int) -> waiting.TaskRead:
        monkeypatch.setattr(waiting, "read_tasks", real_tasks)
        return waiting.TaskRead(now, failed=True)

    monkeypatch.setattr(_cmd_poll, "review_requests", overlap)
    waits.poll(at=NOW + 10)
    shown = waits.shown(capsys, at=NOW + 22)
    assert keys(shown) == ["P-2"]
    assert shown["complete"] is False
    stored = waiting.load(waits.fleet.state / waiting.NAME)
    assert stored is not None
    assert stored.tasks.problems == (waiting.TASKS_UNREAD,)
    assert stored.tasks_started_at == float(NOW + 20)


def test_a_failed_read_does_not_block_a_good_one_that_started_before_it(
    waits: Waits, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    waits.answer = Requests((requested(40, ago=HOUR, repo="other/unwatched"),))
    waits.fleet.tasks(task(1, who="lead", tags=("for-keeper",)))
    waits.poll()
    real_tasks = waiting.read_tasks

    def failing_search(_reviewer: str, _token: str) -> Requests:
        raise Unreachable("later search failed")

    def failing_tasks(_dir: Path, _env: Any, now: int) -> waiting.TaskRead:
        return waiting.TaskRead(now, failed=True)

    def overlap(*args: Any) -> waiting.TaskRead:
        good = real_tasks(*args)
        monkeypatch.setattr(waiting, "read_tasks", failing_tasks)
        monkeypatch.setattr(_cmd_poll, "review_requests", failing_search)
        waits.poll(at=NOW + 20)
        waits.clock = NOW + 21
        return good

    waits.answer = Requests((requested(41, ago=HOUR, repo="other/unwatched"),))
    waits.fleet.tasks(task(2, who="lead", tags=("for-keeper",)))
    monkeypatch.setattr(waiting, "read_tasks", overlap)
    waits.poll(at=NOW + 10)
    shown = waits.shown(capsys, at=NOW + 22)
    assert keys(shown) == ["other/unwatched#41", "P-2"]
    assert shown["complete"] is True


def test_older_poll_reading_does_not_drop_pr_found_by_direct_collect(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    for_keeper = pull_list.Waiting("maintainer", "keeper")
    waits.fleet.pulls(pull(10, "Existing PR", waiting_for=for_keeper))
    waits.poll(at=NOW)
    assert keys(waits.shown(capsys)) == ["o/project#10"]

    # Direct collect at NOW + 15 reads o/project and finds #20 (only in the repo listing,
    # not in the review-request search) alongside #10.
    bind_direct(
        waits,
        {
            "o/project": listed_snap(
                open_pull(10, title="Existing PR", requested_users=("keeper",)),
                open_pull(20, title="New PR", requested_users=("keeper",)),
            )
        },
    )
    assert collect_cmd(waits, capsys, at=NOW + 15)[0] == 0
    assert keys(waits.shown(capsys, at=NOW + 15)) == ["o/project#10", "o/project#20"]

    # An overlapping poll read o/project earlier at NOW + 10 (before #20 began waiting) and
    # saves pulls.json + runs waiting_round AFTER collect. #20 must stay in the waiting list.
    pull_list.save(
        waits.fleet.state / pull_list.NAME,
        {
            "o/project": pull_list.Entry(
                NOW + 10, True, (pull(10, "Existing PR", waiting_for=for_keeper),)
            ),
            "o/other": pull_list.Entry(NOW + 10, True, ()),
        },
        "dev",
        None,
    )
    waits.answer = Requests(())
    poll_cfg = waits.fleet.root / "poll.toml"
    settings = poll.load_settings(poll_cfg)
    assert settings is not None
    paths = _cmd_common.ClockPaths(
        waits.fleet.root, waits.fleet.root, waits.fleet.state, {"PATH": os.defpath}, None
    )
    delivery = _cmd_common.PollDelivery(
        settings, Services(paths.env), (), paths, as_clock=False, faults=[]
    )
    waits.clock = NOW + 20
    waits.patch.setattr(time, "time", lambda: float(NOW + 20))
    _cmd_poll.waiting_round(poll_cfg, delivery, STDOUT, time.monotonic() + 60)
    assert keys(waits.shown(capsys, at=NOW + 20)) == ["o/project#10", "o/project#20"]

    # Same-second poll read_at == listed_read_at also keeps #20, and a repo only the poll read
    # (o/other#30) is included alongside o/project's direct-read items.
    pull_list.save(
        waits.fleet.state / pull_list.NAME,
        {
            "o/project": pull_list.Entry(
                NOW + 15, True, (pull(10, "Existing PR", waiting_for=for_keeper),)
            ),
            "o/other": pull_list.Entry(
                NOW + 15,
                True,
                (
                    replace(
                        pull(30, "Other repo PR", waiting_for=for_keeper),
                        url="https://github.com/o/other/pull/30",
                    ),
                ),
            ),
        },
        "dev",
        None,
    )
    _cmd_poll.waiting_round(poll_cfg, delivery, STDOUT, time.monotonic() + 60)
    assert keys(waits.shown(capsys, at=NOW + 20)) == [
        "o/other#30",
        "o/project#10",
        "o/project#20",
    ]

    # A newer poll (NOW + 300 > NOW + 15) where #20 is finished supersedes the direct read
    # and drops listed_read_at for o/project.
    pull_list.save(
        waits.fleet.state / pull_list.NAME,
        {
            "o/project": pull_list.Entry(
                NOW + 300, True, (pull(10, "Existing PR", waiting_for=for_keeper),)
            ),
            "o/other": pull_list.Entry(
                NOW + 300,
                True,
                (
                    replace(
                        pull(30, "Other repo PR", waiting_for=for_keeper),
                        url="https://github.com/o/other/pull/30",
                    ),
                ),
            ),
        },
        "dev",
        None,
    )
    waits.clock = NOW + 300
    waits.patch.setattr(time, "time", lambda: float(NOW + 300))
    _cmd_poll.waiting_round(poll_cfg, delivery, STDOUT, time.monotonic() + 60)
    assert keys(waits.shown(capsys, at=NOW + 300)) == ["o/other#30", "o/project#10"]
    stored = waiting.load(waits.fleet.state / waiting.NAME)
    assert stored is not None
    assert stored.listed_read_at == {}


def test_direct_collect_saving_last_keeps_new_pr_and_handles_missing_repo_in_pulls(
    waits: Waits, capsys: pytest.CaptureFixture[str]
) -> None:
    for_keeper = pull_list.Waiting("maintainer", "keeper")
    waits.fleet.pulls(pull(10, "Existing PR", waiting_for=for_keeper))
    waits.poll(at=NOW)

    # Poll saves older pulls.json (NOW + 10) first, without #20.
    pull_list.save(
        waits.fleet.state / pull_list.NAME,
        {
            "o/project": pull_list.Entry(
                NOW + 10, True, (pull(10, "Existing PR", waiting_for=for_keeper),)
            ),
            "o/other": pull_list.Entry(
                NOW + 10,
                True,
                (
                    replace(
                        pull(30, "Other repo PR", waiting_for=for_keeper),
                        url="https://github.com/o/other/pull/30",
                    ),
                ),
            ),
        },
        "dev",
        None,
    )
    # Direct collect at NOW + 15 saves last, reading only o/project (finding #20);
    # o/other is not read directly (transient failure) so it keeps the poll's #30.
    bind_direct(
        waits,
        {
            "o/project": listed_snap(
                open_pull(10, title="Existing PR", requested_users=("keeper",)),
                open_pull(20, title="New PR", requested_users=("keeper",)),
            ),
            "o/other": Unreachable("not read"),
        },
    )
    assert collect_cmd(waits, capsys, at=NOW + 15)[0] == 0
    assert keys(waits.shown(capsys, at=NOW + 15)) == [
        "o/other#30",
        "o/project#10",
        "o/project#20",
    ]
    stored = waiting.load(waits.fleet.state / waiting.NAME)
    assert stored is not None
    assert stored.listed_read_at == {"o/project": NOW + 15}

    # If a later poll saves pulls.json without o/project (repo only read by collect),
    # o/project's direct-read items still stay.
    pull_list.save(
        waits.fleet.state / pull_list.NAME,
        {
            "o/other": pull_list.Entry(
                NOW + 20,
                True,
                (
                    replace(
                        pull(30, "Other repo PR", waiting_for=for_keeper),
                        url="https://github.com/o/other/pull/30",
                    ),
                ),
            ),
        },
        "dev",
        None,
    )
    poll_cfg = waits.fleet.root / "poll.toml"
    settings = poll.load_settings(poll_cfg)
    assert settings is not None
    paths = _cmd_common.ClockPaths(
        waits.fleet.root, waits.fleet.root, waits.fleet.state, {"PATH": os.defpath}, None
    )
    delivery = _cmd_common.PollDelivery(
        settings, Services(paths.env), (), paths, as_clock=False, faults=[]
    )
    waits.clock = NOW + 20
    waits.patch.setattr(time, "time", lambda: float(NOW + 20))
    _cmd_poll.waiting_round(poll_cfg, delivery, STDOUT, time.monotonic() + 60)
    assert keys(waits.shown(capsys, at=NOW + 20)) == [
        "o/other#30",
        "o/project#10",
        "o/project#20",
    ]
