from datetime import datetime, time
from pathlib import Path

import pytest

from slimemold.digest import (
    DigestSettings,
    Progress,
    added,
    compose,
    due,
    listing,
    load_progress,
    load_settings,
    save_progress,
)
from slimemold.store import Entry, Page, Problem, Record

NOW = datetime(2027, 1, 15, 8, 5)
SETTINGS = DigestSettings("digest", time(8, 0), ())


def records(*entries: Entry) -> list[Record]:
    return [Record(seq, entry) for seq, entry in enumerate(entries, start=1)]


def start(run: str, job: str, *, service: bool = True, version: str = "1.2.3") -> Entry:
    body = {"job": job, "version": version, "service": service, "pid": 1}
    return Entry(100, run, None, "run-start", body)


def finish(run: str, exit: int) -> Entry:
    return Entry(101, run, None, "run-finish", {"exit": exit})


def event(run: str, **body: object) -> Entry:
    return Entry(100, run, None, "event", {**body, "at": 100})


def test_a_digest_is_due_once_a_day_from_its_time_on() -> None:
    fresh = Progress(None, {})
    assert not due(SETTINGS, fresh, datetime(2027, 1, 15, 7, 59))
    assert due(SETTINGS, fresh, NOW)
    assert not due(SETTINGS, Progress("2027-01-15", {}), datetime(2027, 1, 15, 23, 0))
    assert due(SETTINGS, Progress("2027-01-14", {}), NOW)


def test_the_digest_sums_up_runs_restarts_nudges_builds_and_holds() -> None:
    page = Page(
        records(
            start("a", "clock-tick"),
            event(
                "a",
                event="slot",
                key="sample__20270115-0400",
                action="restart",
                status="awaiting_exit",
            ),
            finish("a", 1),
            start("b", "clock-tick", version="1.2.3+0123456789ab"),
            event("b", event="slot", key="sample__20270115-0400", action="restart", status="fired"),
            event(
                "b", event="slot", key="other__20270115-0420", action="restart", status="deferred"
            ),
            finish("b", 0),
            start("c", "clock-nudge"),
            event("c", event="nudge", status="sent", target="sample", message="cb_0123456789ab"),
            event("c", event="nudge", status="sent", target="preview"),
            finish("c", 0),
            start("manual", "clock-tick", service=False, version="9.9.9"),
            finish("manual", 1),
            event("hold", event="tick", status="paused"),
        ),
        [Problem(20, "body is not JSON")],
        20,
    )
    assert compose(page, ["New in incidents: a.md"], NOW).splitlines() == [
        "Slime Mold, the 24 hours to 2027-01-15 08:05",
        "Clock runs: 1 clock-nudge, 2 clock-tick; failed: 1 clock-tick",
        "Restarts: 1 deferred, 1 fired (not fired: other__20270115-0420)",
        "Nudges sent: 1 sample",
        "Builds that ran: 1.2.3, 1.2.3+0123456789ab",
        "Pause holds: 1",
        "Unreadable history rows: 1",
        "New in incidents: a.md",
    ]


def test_a_quiet_day_still_says_so_and_a_long_digest_is_cut() -> None:
    assert compose(Page([], [], 0), [], NOW).splitlines()[1:] == [
        "Clock runs: none; failed: none",
        "Restarts: none",
        "Nudges sent: none",
        "Builds that ran: none",
    ]
    assert len(compose(Page([], [], 0), ["x" * 5000], NOW)) == 3500


def test_only_names_not_reported_before_are_new_and_long_lists_are_counted() -> None:
    seen = {"/s/incidents": ["a.md"], "/s/proposals": []}
    found = {
        "/s/incidents": ["a.md", "b.md"],
        "/s/proposals": [f"p{n}.md" for n in range(7)],
        "/s/deploys": ["first.md"],
    }
    assert added(seen, found) == [
        "New in incidents: b.md",
        "New in proposals: p0.md, p1.md, p2.md, p3.md, p4.md and 2 more",
    ]


def test_listing_names_the_files_of_each_directory_and_none_for_a_missing_one(
    tmp_path: Path,
) -> None:
    (tmp_path / "incidents/nested").mkdir(parents=True)
    (tmp_path / "incidents/b.md").write_text("")
    (tmp_path / "incidents/a.md").write_text("")
    assert listing([tmp_path / "incidents", tmp_path / "missing"]) == {
        str(tmp_path / "incidents"): ["a.md", "b.md"],
        str(tmp_path / "missing"): [],
    }


def test_settings_are_read_with_home_relative_directories(tmp_path: Path) -> None:
    path = tmp_path / "digest.toml"
    assert load_settings(path, tmp_path) is None
    path.write_text('room = "digest"\nat = "08:00"\nwatch = ["~/state/incidents", "/var/x"]\n')
    assert load_settings(path, tmp_path) == DigestSettings(
        "digest", time(8, 0), (tmp_path / "state/incidents", Path("/var/x"))
    )


@pytest.mark.parametrize(
    "text",
    [
        'at = "08:00"\n',
        'room = "--help"\nat = "08:00"\n',
        'room = "digest"\nat = "8 o\'clock"\n',
        'room = "digest"\nat = 8\n',
        'room = "digest"\nat = "08:00"\nwatch = ["relative/dir"]\n',
        'room = "digest"\nat = "08:00"\ncommand = ["/bin/sh"]\n',
    ],
)
def test_malformed_settings_are_refused(text: str, tmp_path: Path) -> None:
    path = tmp_path / "digest.toml"
    path.write_text(text)
    with pytest.raises(ValueError, match="expected room"):
        load_settings(path, tmp_path)


def test_progress_is_read_back_and_damaged_progress_is_left_alone(tmp_path: Path) -> None:
    path = tmp_path / "digest.json"
    assert load_progress(path) is None
    save_progress(path, Progress("2027-01-15", {"/s": ["a.md"]}))
    assert load_progress(path) == Progress("2027-01-15", {"/s": ["a.md"]})
    for text in ["", "[]", '{"sent": 5, "seen": {}}', '{"sent": null, "seen": {"/s": "a"}}']:
        path.write_text(text)
        with pytest.raises(ValueError, match="unreadable digest state"):
            load_progress(path)
        assert path.read_text() == text
