import json
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from reviews.test_poll_idle import SYNC
from reviews.test_poll_send import MAIN_HEAD, lines
from reviews.test_pulls_cli import CONFIG, STARTED, Fleet, listed, opened
from slimemold import cli
from slimemold.commands import common as _cmd_common
from slimemold.reviews import claims, pull_list, stale_pulls
from slimemold.reviews.poll import Closed, Merge, Pull, Snapshot

DAY = 86400
QUIET = 3 * DAY
SHARED = '[repo."o/shared"]\nowners = ["alder", "birch"]\nreview = "author"\n'


def before(seconds: int) -> str:
    return f"{datetime.fromtimestamp(STARTED - seconds, UTC):%Y-%m-%dT%H:%M:%SZ}"


def aged(number: int, seconds: int, **changes: object) -> Pull:
    text = replace(listed(f"Change {number}"), created=before(seconds), updated=before(seconds))
    return replace(opened(number, "", **changes), listed=text)


def snapshot(*pulls: Pull, merges: tuple[Merge, ...] = (), **more: Any) -> Snapshot:
    return Snapshot(MAIN_HEAD, "SUCCESS", None, pulls, merges, **more)


class Board(Fleet):
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(tmp_path, monkeypatch)
        self.config = tmp_path / "config/slimemold/poll.toml"
        self.config.parent.mkdir(parents=True)
        self.state = tmp_path / "xdg-state/slimemold/clock"
        self.config.write_text(CONFIG + SHARED)
        self.sync = self.config.with_name("config.toml")
        self.sync.write_text(SYNC)
        self.rule = self.config.with_name("stale-pulls.toml")
        self.rule.write_text("quiet_days = 3\n")
        self.parked = self.state / "parked.json"
        self.agent: str | None = "lead-r"
        self.now = STARTED
        self.read = {
            "o/read": snapshot(aged(12, QUIET), aged(10, QUIET - 1)),
            "o/failed": snapshot(aged(4, 9 * DAY)),
            "o/shared": snapshot(aged(7, 5 * DAY)),
        }
        monkeypatch.setattr(time, "time", lambda: self.now)
        monkeypatch.setattr(_cmd_common, "calling_agent", self.calling)

    def calling(self) -> str:
        if self.agent is None:
            raise ValueError("no fleet agent's session is calling (fixture)")
        return self.agent

    def pr(self, action: str, ref: str, *more: str) -> int:
        slug, number = ref.split("#")
        url = f"https://github.com/{slug}/pull/{number}"
        return cli.main(["pr", action, url, *more])

    def park(self, ref: str, reason: str = "waits for the release") -> int:
        return self.pr("park", ref, "--reason", reason)


@pytest.fixture
def board(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Board:
    found = Board(tmp_path, monkeypatch)
    assert found.run() == 0
    return found


Capture = pytest.CaptureFixture[str]


def shown(board: Board, capsys: Capture) -> tuple[dict[str, dict[str, Any]], list[str]]:
    capsys.readouterr()
    assert board.show() == 0
    printed = capsys.readouterr()
    assert printed.err == ""
    found = json.loads(printed.out)
    assert found["schema_version"] == 1
    rows = {f"{r['repo']}#{p['number']}": p for r in found["repos"] for p in r["pulls"]}
    return rows, found["warnings"]


def marks(board: Board, capsys: Capture) -> dict[str, tuple[object, object]]:
    rows, warnings = shown(board, capsys)
    assert warnings == []
    return {ref: (p["stale"], p["parked"]) for ref, p in rows.items() if "stale" in p}


def problems(capsys: Capture) -> list[str]:
    found = [line for line in lines(capsys) if line["status"] == "stale-pulls-error"]
    return [str(line["error"]) for line in found]


def refused(board: Board, capsys: Capture, code: int) -> str:
    printed = capsys.readouterr()
    assert (code, printed.out, printed.err.count("\n")) == (1, "", 1)
    return printed.err


def test_a_pull_request_is_stale_from_the_full_quiet_time_on_unless_the_maintainer_has_it(
    board: Board, capsys: Capture
) -> None:
    rows, _ = shown(board, capsys)
    assert rows["o/failed#4"]["waiting_for"]["kind"] == "maintainer"
    assert marks(board, capsys) == {
        "o/read#12": (True, None),
        "o/read#10": (False, None),
        "o/failed#4": (False, None),
        "o/shared#7": (True, None),
    }


def test_quiet_time_counts_to_the_last_read_so_an_outage_makes_nothing_stale(
    board: Board, capsys: Capture
) -> None:
    board.now = STARTED + 10 * DAY
    board.down.add("o/read")
    assert board.run() == 0
    assert marks(board, capsys)["o/read#10"] == (False, None)
    board.down.clear()
    assert board.run() == 0
    assert marks(board, capsys)["o/read#10"] == (True, None)


def test_a_draft_is_judged_like_an_open_one_and_a_finished_one_has_no_marks(
    board: Board, capsys: Capture
) -> None:
    ended = replace(listed("Done"), updated=before(9 * DAY), closed=before(9 * DAY))
    board.read["o/read"] = snapshot(
        aged(12, QUIET, draft=True),
        merges=(Merge(9, "dev", before(9 * DAY), listed=ended),),
        closed=(Closed(8, "dev", ended),),
    )
    assert board.run() == 0
    rows, _ = shown(board, capsys)
    assert (rows["o/read#12"]["state"], rows["o/read#12"]["stale"]) == ("draft", True)
    assert {"stale", "parked"}.isdisjoint(rows["o/read#9"].keys() | rows["o/read#8"].keys())


def test_the_agent_parks_and_unparks_its_pull_request(board: Board, capsys: Capture) -> None:
    capsys.readouterr()
    stored = (board.state / pull_list.NAME).read_bytes()
    assert board.park("o/read#12") == 0
    board.now += 60
    assert board.park("O/Read#12") == 0
    parked = {"reason": "waits for the release", "at": STARTED, "by": "lead-r"}
    said = {"event": "park", "repo": "o/read", "number": 12, "agent": "lead-r", "parked": parked}
    assert lines(capsys) == [
        {**said, "status": "parked", "at": STARTED},
        {**said, "status": "already-parked", "at": STARTED + 60},
    ]
    assert marks(board, capsys)["o/read#12"] == (False, parked)
    assert board.parked.stat().st_mode & 0o077 == 0
    assert board.park("o/read#12", "waits for the new runner") == 0
    changed = {"reason": "waits for the new runner", "at": STARTED + 60, "by": "lead-r"}
    assert marks(board, capsys)["o/read#12"] == (False, changed)
    capsys.readouterr()
    assert board.pr("unpark", "o/read#12") == 0
    assert board.pr("unpark", "o/read#12") == 0
    assert [(line["status"], line["parked"]) for line in lines(capsys)] == [
        ("unparked", None),
        ("not-parked", None),
    ]
    assert marks(board, capsys)["o/read#12"] == (True, None)
    assert (board.state / pull_list.NAME).read_bytes() == stored


def test_the_claimant_parks_in_a_repository_with_owners(board: Board, capsys: Capture) -> None:
    capsys.readouterr()
    board.agent = "alder"
    message = refused(board, capsys, board.park("o/shared#7"))
    assert "no agent has claimed o/shared#7; its agent claims it first" in message
    claims.save(board.state / claims.NAME, {"O/Shared": {7: "alder"}})
    assert board.park("o/shared#7") == 0
    board.agent = "birch"
    capsys.readouterr()
    assert "only alder, the agent of o/shared#7" in refused(
        board, capsys, board.pr("unpark", "o/shared#7")
    )


@pytest.mark.parametrize(
    ("agent", "caller"),
    [
        ("lead-f", "lead-f is calling"),
        (None, "no fleet agent's session is calling (fixture)"),
    ],
)
@pytest.mark.parametrize("action", ["park", "unpark"])
def test_anyone_but_the_agent_is_refused_and_told_whom_to_ask(
    board: Board, capsys: Capture, agent: str | None, caller: str, action: str
) -> None:
    assert board.park("o/read#12") == 0
    kept = board.parked.read_bytes()
    capsys.readouterr()
    board.agent = agent
    more = ["--reason", "mine now"] if action == "park" else []
    assert refused(board, capsys, board.pr(action, "o/read#12", *more)) == (
        f"slimemold pr {action}: {caller}; only lead-r, the agent of o/read#12, "
        "may park or unpark it, and a dispatched worker asks lead-r\n"
    )
    assert board.parked.read_bytes() == kept


@pytest.mark.parametrize(
    ("ref", "reason", "message"),
    [
        ("o/read#99", "why", "the list does not show o/read#99 as open or draft"),
        ("o/other#1", "why", "o/other is not a repository the poll watches"),
        ("o/read#0", "why", "expected https://github.com/"),
        ("o/read#12", " \n\t\x1b ", "expected a reason"),
    ],
)
def test_a_parking_that_cannot_stand_is_refused(
    board: Board, capsys: Capture, ref: str, reason: str, message: str
) -> None:
    capsys.readouterr()
    assert message in refused(board, capsys, board.park(ref, reason))
    assert not board.parked.exists()


def test_parking_needs_the_poll_and_its_list(board: Board, capsys: Capture) -> None:
    capsys.readouterr()
    (board.state / pull_list.NAME).unlink()
    assert "no pull request list yet" in refused(board, capsys, board.park("o/read#12"))
    board.config.unlink()
    assert "the poll is off" in refused(board, capsys, board.park("o/read#12"))


def test_a_reason_is_one_clean_line_of_at_most_200_characters(
    board: Board, capsys: Capture
) -> None:
    assert board.park("o/read#12", "  waits\nfor\tthe \x1b[31mrelease\u202e ") == 0
    parked: Any = marks(board, capsys)["o/read#12"][1]
    assert parked["reason"] == "waits for the [31mrelease"
    assert board.park("o/read#12", "x" * 201) == 0
    parked = marks(board, capsys)["o/read#12"][1]
    assert parked["reason"] == "x" * 199 + "…"
    assert board.park("o/read#12", "y" * 200) == 0
    parked = marks(board, capsys)["o/read#12"][1]
    assert parked["reason"] == "y" * 200


def test_without_the_rule_file_nothing_is_known_stored_or_forgotten(
    board: Board, capsys: Capture
) -> None:
    assert board.park("o/read#12") == 0
    kept = board.parked.read_bytes()
    board.rule.unlink()
    board.read["o/read"] = snapshot()
    capsys.readouterr()
    assert "parking is off" in refused(board, capsys, board.park("o/failed#4"))
    assert "parking is off" in refused(board, capsys, board.pr("unpark", "o/read#12"))
    assert board.run() == 0
    assert set(marks(board, capsys).values()) == {(None, None)}
    assert board.parked.read_bytes() == kept
    board.parked.unlink()
    board.parked.with_name("parked.lock").unlink()
    assert board.run() == 0
    assert list(board.state.glob("parked*")) == []
    board.rule.write_text("quiet_days = 3\n")
    assert board.run() == 0
    assert list(board.state.glob("parked*")) == []


def ended_by_close(pull: Pull) -> Snapshot:
    assert pull.listed is not None
    return snapshot(
        closed=(Closed(pull.number, "dev", replace(pull.listed, closed=before(0))),),
        truncated=True,
    )


def ended_by_merge(pull: Pull) -> Snapshot:
    assert pull.listed is not None
    merged = replace(pull.listed, closed=before(0), merged_by="dev")
    return snapshot(merges=(Merge(pull.number, "dev", before(0), listed=merged),), truncated=True)


def gone(_: Pull) -> Snapshot:
    return snapshot()


@pytest.mark.parametrize("ended", [ended_by_close, ended_by_merge, gone])
def test_parking_is_forgotten_when_the_pull_request_ends(
    board: Board, capsys: Capture, ended: Callable[[Pull], Snapshot]
) -> None:
    assert board.park("o/read#12") == 0
    board.agent = "lead-f"
    assert board.park("o/failed#4") == 0
    board.read["o/read"] = ended(aged(12, QUIET))
    assert board.run() == 0
    assert stale_pulls.load(board.parked).keys() == {"o/failed"}
    board.read["o/read"] = snapshot(aged(12, QUIET))
    assert board.run() == 0
    assert marks(board, capsys)["o/read#12"] == (True, None)
    board.read["o/failed"] = ended(aged(4, QUIET))
    assert board.run() == 0
    assert not board.parked.exists()


def test_a_read_that_does_not_show_the_end_keeps_the_parking(board: Board) -> None:
    assert board.park("o/read#12") == 0
    kept = board.parked.read_bytes()
    board.read["o/read"] = snapshot(aged(10, 1), truncated=True)
    assert board.run() == 0
    assert board.parked.read_bytes() == kept
    board.down.add("o/read")
    assert board.run() == 0
    assert board.parked.read_bytes() == kept
    (board.state / pull_list.NAME).unlink()
    assert board.run() == 0
    assert board.parked.read_bytes() == kept


def test_parking_goes_with_a_repository_the_poll_no_longer_watches(board: Board) -> None:
    assert board.park("o/read#12") == 0
    board.config.write_text(CONFIG.partition("[repo")[0] + SHARED)
    assert board.run() == 0
    assert not board.parked.exists()


def test_a_poll_beside_a_running_park_command_forgets_on_its_next_run(
    board: Board, capsys: Capture
) -> None:
    assert board.park("o/read#12") == 0
    board.read["o/read"] = snapshot()
    capsys.readouterr()
    with stale_pulls.locked(board.state):
        assert board.run() == 0
    assert problems(capsys) == []
    assert board.parked.exists()
    assert board.run() == 0
    assert not board.parked.exists()


@pytest.mark.parametrize("text", ["quiet_days = 0"])
def test_an_invalid_rule_file_gives_no_marks_and_says_why(
    board: Board, capsys: Capture, text: str
) -> None:
    board.rule.write_text(text)
    rows, warnings = shown(board, capsys)
    assert {(p["stale"], p["parked"]) for p in rows.values()} == {(None, None)}
    assert len(warnings) == 1 and warnings[0].startswith(f"{board.rule}: ")
    assert str(board.rule) in refused(board, capsys, board.park("o/read#12"))
    assert board.run() == 0
    assert [error.startswith(f"{board.rule}: ") for error in problems(capsys)] == [True]


GOOD = {"reason": "why", "at": 1, "by": "lead-r"}


@pytest.mark.parametrize("text", ["{"])
def test_a_damaged_parking_file_is_named_and_left_alone(
    board: Board, capsys: Capture, text: str
) -> None:
    whole = {"version": 1, "repos": {"o/read": {"12": GOOD}}}
    board.parked.write_text(json.dumps(whole))
    assert marks(board, capsys)["o/read#12"] == (False, GOOD)
    board.parked.write_text(text)
    rows, warnings = shown(board, capsys)
    assert {(p["stale"], p["parked"]) for p in rows.values()} == {(None, None)}
    said = f"{board.parked}: unreadable parked pull requests"
    assert len(warnings) == 1 and warnings[0].startswith(said)
    assert said in refused(board, capsys, board.park("o/read#12"))
    assert board.run() == 0
    assert [error[: len(said)] for error in problems(capsys)] == [said]
    assert board.parked.read_text() == text


def test_a_parking_file_that_cannot_be_opened_is_named(board: Board, capsys: Capture) -> None:
    board.parked.mkdir()
    rows, warnings = shown(board, capsys)
    assert {(p["stale"], p["parked"]) for p in rows.values()} == {(None, None)}
    assert len(warnings) == 1 and str(board.parked) in warnings[0]
    assert board.run() == 0
    assert [str(board.parked) in error for error in problems(capsys)] == [True]


@pytest.mark.parametrize(("days", "stale"), [(4, {7})])
def test_the_rule_file_sets_the_quiet_time(
    board: Board, capsys: Capture, days: int, stale: set[int]
) -> None:
    board.rule.write_text(f"quiet_days = {days}\n")
    rows, _ = shown(board, capsys)
    assert {p["number"] for p in rows.values() if p["stale"]} == stale


def test_a_repository_named_with_capitals_is_parked_kept_and_unparked(
    board: Board, capsys: Capture
) -> None:
    board.config.write_text(board.config.read_text().replace("o/read", "O/Read"))
    board.read["O/Read"] = board.read.pop("o/read")
    assert board.run() == 0
    assert board.park("o/read#12") == 0
    assert board.run() == 0
    assert marks(board, capsys)["O/Read#12"][0] is False
    assert board.park("O/Read#12", "waits for the new runner") == 0
    assert board.pr("unpark", "O/Read#12") == 0
    assert marks(board, capsys)["O/Read#12"] == (True, None)
    assert board.park("O/Read#12") == 0
    board.read["O/Read"] = snapshot()
    assert board.run() == 0
    assert not board.parked.exists()


@pytest.mark.parametrize("ended", [ended_by_close, ended_by_merge])
def test_a_listed_pull_request_that_ended_cannot_be_parked(
    board: Board, capsys: Capture, ended: Callable[[Pull], Snapshot]
) -> None:
    board.read["o/read"] = ended(aged(12, QUIET))
    assert board.run() == 0
    assert shown(board, capsys)[0]["o/read#12"]["state"] in ("closed", "merged")
    assert "does not show o/read#12 as open" in refused(board, capsys, board.park("o/read#12"))


def test_unparking_does_not_need_the_list(board: Board) -> None:
    assert board.park("o/read#12") == 0
    (board.state / pull_list.NAME).unlink()
    assert board.pr("unpark", "o/read#12") == 0
    assert not board.parked.exists()


def test_a_new_agent_with_the_same_reason_takes_the_parking_over(
    board: Board, capsys: Capture
) -> None:
    assert board.park("o/read#12") == 0
    board.config.write_text(board.config.read_text().replace("lead-r", "lead-z"))
    board.agent = "lead-z"
    assert board.park("o/read#12") == 0
    parked: Any = marks(board, capsys)["o/read#12"][1]
    assert parked["by"] == "lead-z"


def test_claims_that_disagree_are_named_and_do_not_concern_a_lead(
    board: Board, capsys: Capture
) -> None:
    path = board.state / claims.NAME
    claims.save(path, {"O/Shared": {7: "alder"}, "O/shared": {7: "birch"}})
    board.agent = "alder"
    capsys.readouterr()
    message = refused(board, capsys, board.park("o/shared#7"))
    assert f"{path}: the claims of o/shared#7 name different agents" in message
    path.write_text("{")
    board.agent = "lead-r"
    assert board.park("o/read#12") == 0


@pytest.mark.parametrize("option", ["--config", "--state-dir"])
@pytest.mark.parametrize("action", ["park", "unpark"])
def test_the_caller_cannot_choose_the_files_that_say_whose_it_is(
    board: Board, tmp_path: Path, action: str, option: str
) -> None:
    more = ["--reason", "mine"] if action == "park" else []
    with pytest.raises(SystemExit) as refusal:
        board.pr(action, "o/read#12", *more, option, str(tmp_path))
    assert refusal.value.code == 2


def test_parking_reads_the_list_and_writes_under_its_lock(
    board: Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = []

    def under_lock(name: str, real: Callable[..., Any]) -> Callable[..., Any]:
        def call(*args: Any) -> Any:
            with pytest.raises(BlockingIOError), stale_pulls.locked(board.state, wait=False):
                pass
            seen.append(name)
            return real(*args)

        return call

    monkeypatch.setattr(stale_pulls, "load", under_lock("parked", stale_pulls.load))
    monkeypatch.setattr(pull_list, "load", under_lock("list", pull_list.load))
    monkeypatch.setattr(stale_pulls, "save", under_lock("save", stale_pulls.save))
    assert board.park("o/read#12") == 0
    assert seen == ["parked", "list", "save"]


def test_a_poll_between_the_two_reads_of_a_list_makes_nothing_stale(
    board: Board, capsys: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert board.park("o/read#12") == 0
    board.read["o/read"] = ended_by_close(aged(12, QUIET))
    waiting = [board.run]

    def then_poll(real: Callable[..., Any]) -> Callable[..., Any]:
        def call(*args: Any) -> Any:
            found = real(*args)
            if waiting:
                assert waiting.pop()() == 0
            return found

        return call

    monkeypatch.setattr(stale_pulls, "load", then_poll(stale_pulls.load))
    monkeypatch.setattr(pull_list, "load", then_poll(pull_list.load))
    capsys.readouterr()
    assert board.show() == 0
    shown_last = json.loads(capsys.readouterr().out.splitlines()[-1])
    rows = [p for r in shown_last["repos"] if r["repo"] == "o/read" for p in r["pulls"]]
    assert [p.get("stale") for p in rows if p["number"] == 12] == [None]


def memory_item(number: int, seconds: int, kind: str = "merge") -> pull_list.Item:
    updated = STARTED - seconds
    return pull_list.Item(
        number=number,
        url=f"https://github.com/o/repo/pull/{number}",
        title=f"Change {number}",
        state="open",
        agent="lead-r",
        head=MAIN_HEAD,
        checks="passing",
        conflict=False,
        created_at=updated,
        updated_at=updated,
        closed_at=None,
        closed_by=None,
        closing_comment=None,
        merged_at=None,
        merged_by=None,
        answers=pull_list.Answers(None, None),
        maintainer_text=None,
        look_closer_text=None,
        waiting_for=pull_list.Waiting(kind, None),
    )


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("", id="empty"),
        pytest.param("quiet_days = -1", id="negative"),
        pytest.param("quiet_days = true", id="bool"),
        pytest.param("quiet_days = 1.5", id="float"),
        pytest.param('quiet_days = "3"', id="string"),
        pytest.param("quiet_days = 3\nother = 1", id="extra-key"),
        pytest.param("quiet_days =", id="syntax"),
    ],
)
def test_parse_quiet_days_rejects_invalid_rule_text(text: str) -> None:
    with pytest.raises(ValueError):
        stale_pulls.parse_quiet_days(text)


def test_load_quiet_days_wraps_deep_nesting(tmp_path: Path) -> None:
    rule = tmp_path / stale_pulls.CONFIG
    rule.write_text("quiet_days = " + "[" * 5000)
    with pytest.raises(ValueError) as failure:
        stale_pulls.load_quiet_days(rule)
    assert str(failure.value).startswith(f"{rule}: ")


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("[]", id="root-list"),
        pytest.param('{"version": 1}', id="missing-repos"),
        pytest.param(json.dumps({"version": 2, "repos": {}}), id="wrong-version"),
        pytest.param(json.dumps({"version": True, "repos": {}}), id="bool-version"),
        pytest.param(
            json.dumps({"version": 1, "repos": {"O/Read": {"12": GOOD}}}),
            id="uppercase-slug",
        ),
        pytest.param(
            json.dumps({"version": 1, "repos": {"o/read": {"012": GOOD}}}),
            id="leading-zero-number",
        ),
        *(
            pytest.param(
                json.dumps({"version": 1, "repos": {"o/read": {"12": {**GOOD, **changed}}}}),
                id=name,
            )
            for name, changed in (
                ("empty-reason", {"reason": ""}),
                ("newline-reason", {"reason": "a\nb"}),
                ("long-reason", {"reason": "x" * 201}),
                ("bool-at", {"at": True}),
                ("negative-at", {"at": -1}),
                ("invalid-by", {"by": "Not A Name"}),
            )
        ),
    ],
)
def test_decode_rejects_invalid_values(text: str) -> None:
    parsed = json.loads(text)
    with pytest.raises(ValueError):
        stale_pulls.decode(parsed)


@pytest.mark.parametrize(
    "data",
    [
        pytest.param({"version": 1, "repos": []}, id="repos-list"),
        pytest.param({"version": 1, "repos": {"o/read": []}}, id="pulls-list"),
        pytest.param(
            {"version": 1, "repos": {"o/read": {"12": {**GOOD, "more": 1}}}}, id="extra-key"
        ),
    ],
)
def test_load_wraps_non_value_decode_errors(tmp_path: Path, data: object) -> None:
    path = tmp_path / stale_pulls.NAME
    path.write_text(json.dumps(data))
    said = f"{path}: unreadable parked pull requests"
    with pytest.raises(ValueError) as failure:
        stale_pulls.load(path)
    assert str(failure.value).startswith(said)


@pytest.mark.parametrize(
    ("days", "expected"),
    [
        pytest.param(1, {12, 10, 7}, id="one-day"),
        pytest.param(6, set(), id="six-days"),
    ],
)
def test_stale_respects_quiet_days_setting(days: int, expected: set[int]) -> None:
    items = (
        memory_item(12, QUIET),
        memory_item(10, QUIET - 1),
        memory_item(4, 9 * DAY, kind="maintainer"),
        memory_item(7, 5 * DAY),
    )
    found = pull_list.Entry(STARTED, True, items)
    assert {item.number for item in items if stale_pulls.stale(days, found, item, None)} == expected
