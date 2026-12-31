import json
from dataclasses import replace
from datetime import datetime, time
from pathlib import Path

import pytest

from reviews.test_poll_stale import Nudged
from reviews.test_stale_pulls import DAY, QUIET, Capture, aged, ended_by_close, snapshot
from slimemold.commands import clock_jobs as _cmd_clock_jobs
from slimemold.commands import common as _cmd_common
from slimemold.diagnostics import digest
from slimemold.diagnostics.digest import (
    DigestSettings,
    Progress,
    Sources,
    TaskBoard,
    done_part,
    draft,
)
from slimemold.reviews import reviewed_merges, stale_pulls
from slimemold.reviews.stale_pulls import Standing
from slimemold.reviews.updates import Entry, Leftover

NOW = datetime(2027, 1, 13, 8, 5)
AT = int(NOW.timestamp())
SETTINGS = DigestSettings("digest", time(8))
HEADING = "Open without progress:"


@pytest.fixture(autouse=True)
def without_the_waiting_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_cmd_clock_jobs, "listed_waiting", lambda paths, now: None)


def text(sources: Sources) -> str:
    pending = draft(SETTINGS, Progress(None, {}), sources, NOW).pending
    assert pending is not None
    return pending.text


def standing(*rows: Standing) -> list[str]:
    shown = Sources({}, standing=rows)
    parts = text(shown).split("\n\n")
    return next((part.split("\n") for part in parts if part.startswith(HEADING)), [])


def row(number: int, days: int, reason: str | None = None, **more: object) -> Standing:
    base = Standing("owner/gadgets", number, days, "alder", AT, reason)
    return replace(base, **more)  # type: ignore[arg-type]


def test_stale_and_parked_ones_share_a_part_that_names_days_agent_and_reason() -> None:
    assert standing(
        row(12, 9),
        row(3, 1, repo="owner/widgets", agent=None, read_at=AT - 30 * 3600),
        row(4, 3, read_at=AT - 26 * 3600 + 1),
        row(9, 14, "waits for the upstream release that fixes the parser, expected soon"),
    ) == [
        HEADING,
        "gadgets#12: 9 days, alder",
        "widgets#3: 1 day, no agent, read 30h ago",
        "gadgets#4: 3 days, alder",
        "gadgets#9: 14 days, alder, parked: waits for the upstream release that fixes th…",
    ]


@pytest.mark.parametrize(
    ("stale", "parked", "last"),
    [
        (30, 0, "and 22 more"),
        (30, 4, "and 22 more, 4 more parked"),
        (2, 9, "and 7 more parked"),
        (0, 9, "and 7 more parked"),
        (8, 0, "gadgets#108: 4 days, alder"),
    ],
)
def test_the_part_keeps_to_300_characters_and_counts_what_does_not_fit(
    stale: int, parked: int, last: str
) -> None:
    lines = standing(
        *(row(100 + n, 4) for n in range(1, stale + 1)),
        *(row(200 + n, 4, "waits " * 30) for n in range(parked)),
    )
    assert lines[-1] == last
    assert max(map(len, lines)) <= 80
    assert len("\n".join(lines)) <= 300


def test_the_part_the_guide_shows_is_at_its_limit() -> None:
    guide = (Path(__file__).parents[2] / "docs/user/github-poll.md").read_text()
    shown = guide.partition("This one is at its limit:\n\n  ```text\n")[2].partition("\n  ```")[0]
    shown = "\n".join(line.removeprefix("  ") for line in shown.splitlines())
    reason = "waits for the upstream release that fixes the parser, expected in January"
    stale = (row(12, 9), row(3, 6, repo="owner/widgets", agent=None, read_at=AT - 30 * 3600))
    parked = [row(n, 14, reason, agent="birch") for n in (9, 21, 22, 23)]
    assert "\n".join(standing(*stale, row(15, 4), *parked)) == shown


def full(rows: list[Standing], *, merges: bool = True, limited: int = 0) -> Sources:
    many = tuple(reviewed_merges.Item(n, "2027-01-12", False) for n in range(1000, 1200))
    repository = reviewed_merges.Repository("Pat", "2027-01-01T00:00:00Z", many)
    return Sources(
        {f"agent{n}": "## Next\n" + "z" * 500 for n in range(30)},
        {f"o/{n:02}": Entry(AT, (Leftover(f"o/{n:02}", 1, "major"),)) for n in range(40)},
        "Pat" if merges else None,
        {f"o/m{n}": repository for n in range(9)} if merges else {},
        tasks=TaskBoard(
            done_part(tuple(f"{n:03}" for n in range(400))),
            tuple(f"{n:03}." for n in range(400)),
        ),
        rate_limited=tuple(f"agent{n}" for n in range(limited)),
        standing=rows,
    )


def sizes(sources: Sources) -> list[int]:
    return [len(part) for part in text(sources).split("\n\n")]


CROWD = [row(n, 4) for n in range(100, 200)]


def test_the_fullest_day_fits_with_every_part_at_its_share() -> None:
    part_sizes = sizes(full(CROWD))
    assert part_sizes[:6] == [32, 660, 623, 759, 221, 250]
    assert part_sizes[6] > digest.MERGES_ROOM
    assert len(text(full(CROWD))) < digest.MESSAGE_LIMIT
    ceilings = [
        digest.DONE_ROOM,
        digest.OPEN_ROOM - 200 - 150,
        digest.NEXT_ROOM - 250 - 150,
        digest.UPDATES_ROOM,
        digest.STALE_ROOM,
        digest.MERGES_ROOM,
    ]
    title = len("Slime Mold, Wednesday 2027-01-13")
    assert title + sum(2 + room for room in ceilings) == 3194
    assert digest.MESSAGE_LIMIT == 3500


@pytest.mark.parametrize(
    ("merges", "absent", "present"),
    [(True, (773, 908), (623, 759)), (False, (973, 1157), (823, 1007))],
)
def test_the_plan_and_the_next_steps_give_up_150_each_only_when_the_part_is_there(
    merges: bool, absent: tuple[int, int], present: tuple[int, int]
) -> None:
    assert sizes(full([], merges=merges))[2:4] == [*absent]
    assert sizes(full(CROWD, merges=merges))[2:4] == [*present]


def test_the_rate_limit_lines_get_only_what_the_other_parts_leave() -> None:
    names = tuple(f"{'agent-' * 9}{n:02}" for n in range(9))
    crowded = replace(full(CROWD), rate_limited=names)
    crowded = replace(crowded, notes={})
    assert text(crowded).count("Last Claude turn was rate-limited") == 2
    busiest = replace(full(CROWD), rate_limited=names)
    assert text(busiest).split("\n\n")[:6] == text(full(CROWD)).split("\n\n")[:6]
    assert text(busiest).count("Last Claude turn was rate-limited") == 2
    assert len(text(busiest)) < 3500
    without_merges = replace(full(CROWD, merges=False), rate_limited=names)
    assert text(without_merges).startswith(text(full(CROWD, merges=False)))


class Daily(Nudged):
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(tmp_path, monkeypatch)
        self.config.with_name("digest.toml").write_text('room = "digest"\nat = "00:00"\n')
        home = self.config.parent.parent
        self.paths = _cmd_common.ClockPaths(home.parent, home, self.state, {})

    def digest(self) -> str:
        _cmd_clock_jobs.send_digest(self.paths, datetime.fromtimestamp(self.now))
        return self.alerts[-1][2] if self.alerts else ""


@pytest.fixture
def daily(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Daily:
    found = Daily(tmp_path, monkeypatch)
    found.read["o/read"] = snapshot(aged(12, QUIET), aged(10, 9 * DAY), aged(8, DAY))
    assert found.run() == 0
    return found


def test_the_digest_lists_stale_and_parked_pull_requests_of_the_stored_list(daily: Daily) -> None:
    assert daily.park("o/read#8", "waits for the release") == 0
    assert daily.digest().split("\n\n")[1:] == [
        (
            "Open without progress:\n"
            "read#10: 9 days, lead-r\n"
            "read#12: 3 days, lead-r\n"
            "read#8: 1 day, lead-r, parked: waits for the release"
        )
    ]


def test_the_digest_has_no_such_part_without_the_rule_file_or_with_nothing_to_show(
    daily: Daily,
) -> None:
    assert daily.park("o/read#8") == 0
    daily.rule.unlink()
    assert HEADING not in daily.digest()
    daily.rule.write_text("quiet_days = 30\n")
    assert daily.pr("unpark", "o/read#8") == 0
    daily.later(DAY)
    assert HEADING not in daily.digest()
    assert len(daily.alerts) == 2


@pytest.mark.parametrize("damaged", ["rule", "parked", "list", "no list"])
def test_a_part_that_cannot_be_told_says_so_in_one_sentence(
    daily: Daily, capsys: Capture, damaged: str
) -> None:
    file = {"rule": daily.rule, "parked": daily.parked}.get(damaged, daily.state / "pulls.json")
    if damaged == "no list":
        file.unlink()
    else:
        file.write_text("{")
    capsys.readouterr()
    assert daily.digest().split("\n\n")[1:] == [
        "Pull requests open without progress could not be read."
    ]
    error = json.loads(capsys.readouterr().err)
    assert (error["event"], str(file) in error["error"]) == ("stale-pulls", True)


def test_a_saved_digest_keeps_its_text_when_it_is_sent_again(daily: Daily, capsys: Capture) -> None:
    daily.refuse = RuntimeError("fixture")
    daily.digest()
    saved = json.loads((daily.state / "digest.json").read_text())["pending"]["text"]
    daily.refuse = None
    assert daily.park("o/read#12") == 0
    daily.rule.write_text("{")
    capsys.readouterr()
    assert daily.digest() == saved
    daily.digest()
    assert (len(daily.alerts), capsys.readouterr().err) == (1, "")
    assert "read#12: 3 days, lead-r" in saved


def test_a_parked_pull_request_that_ended_is_not_shown(daily: Daily) -> None:
    assert daily.park("o/read#8") == 0
    daily.read["o/read"] = ended_by_close(aged(8, DAY))
    with stale_pulls.locked(daily.state):
        assert daily.run() == 0
    assert daily.parked.exists()
    assert HEADING not in daily.digest()
