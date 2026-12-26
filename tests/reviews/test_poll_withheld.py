import copy
import json
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from reviews.test_github import HEAD_ROLLUP, MAIN_ROLLUP, REPLY, WHOLE
from reviews.test_poll_send import CONFIG, World, lines
from slimemold import cli
from slimemold.commands import poll as _cmd_poll
from slimemold.reviews import github
from slimemold.reviews.poll_memory import WITHHELD_FAULT
from slimemold.scheduler.clock_io import ServiceError

PRIVATE = "Resource not accessible by personal access token"
OLD, NEW, LATER = "1" * 40, "2" * 40, "3" * 40
STAMP = "2026-01-02T00:00:00Z"


def head_rollup(index: int) -> list[object]:
    return [*HEAD_ROLLUP[:3], index, *HEAD_ROLLUP[4:]]


@dataclass(frozen=True)
class Open:
    number: int
    head: str
    checks: str | None = "SUCCESS"
    mergeable: str = "MERGEABLE"
    refused: bool = False


def node(item: Open) -> dict[str, Any]:
    state = None if item.checks is None or item.refused else {"state": item.checks}
    commit: dict[str, Any] = {
        "oid": item.head,
        "statusCheckRollup": state,
        "checkSuites": {"nodes": []},
    }
    return {
        "number": item.number,
        "isDraft": False,
        "headRefOid": item.head,
        "mergeable": item.mergeable,
        "title": f"Change {item.number}",
        "createdAt": STAMP,
        "updatedAt": STAMP,
        "author": {"login": "dev"},
        "reviewRequests": {"pageInfo": WHOLE, "nodes": []},
        "latestReviews": {"pageInfo": WHOLE, "nodes": []},
        "commits": {"nodes": [{"commit": commit}]},
    }


def merged_node(number: int) -> dict[str, Any]:
    return {
        "number": number,
        "mergedAt": f"2026-01-0{number}T00:00:00Z",
        "updatedAt": f"2026-01-0{number}T00:00:00Z",
        "author": {"login": "dev"},
        "title": f"Change {number}",
        "createdAt": STAMP,
        "closedAt": STAMP,
        "headRefOid": OLD,
        "mergedBy": {"login": "dev"},
    }


def answer(
    main: str,
    main_checks: str | None,
    pulls: tuple[Open, ...],
    *,
    main_refused: bool = False,
    merged: tuple[int, ...] = (),
) -> dict[str, Any]:
    reply: dict[str, Any] = copy.deepcopy(REPLY)
    repository = reply["data"]["repository"]
    target = repository["defaultBranchRef"]["target"]
    target["oid"] = main
    target["statusCheckRollup"] = (
        None if main_checks is None or main_refused else {"state": main_checks}
    )
    repository["open"]["nodes"] = [node(item) for item in pulls]
    repository["merged"]["nodes"] = [merged_node(number) for number in merged]
    repository["closed"] = {"pageInfo": WHOLE, "nodes": []}
    errors = [
        *([MAIN_ROLLUP] if main_refused else []),
        *(head_rollup(i) for i, item in enumerate(pulls) if item.refused),
    ]
    if errors:
        reply["errors"] = [{"type": "FORBIDDEN", "path": p, "message": PRIVATE} for p in errors]
    return reply


class Hub(World):
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(tmp_path, monkeypatch)
        self.reply: dict[str, Any] = answer(OLD, "SUCCESS", ())
        monkeypatch.setattr(_cmd_poll, "fetch", partial(github.fetch, send=self.send_reply))

    def send_reply(self, body: bytes, token: str) -> bytes:
        return json.dumps(self.reply).encode()

    def round(self, capsys: pytest.CaptureFixture[str]) -> tuple[int, list[dict[str, object]]]:
        capsys.readouterr()
        code = self.run()
        return code, lines(capsys)

    def preview(self, capsys: pytest.CaptureFixture[str]) -> tuple[int, list[dict[str, object]]]:
        capsys.readouterr()
        code = cli.main(["poll", "--config", str(self.config), "--state-dir", str(self.state)])
        return code, lines(capsys)

    def pulls_json(self, capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
        capsys.readouterr()
        argv = ["pulls", "--json", "--config", str(self.config), "--state-dir", str(self.state)]
        assert cli.main(argv) == 0
        (repo,) = json.loads(capsys.readouterr().out)["repos"]
        return [row for row in repo["pulls"] if row["state"] in ("open", "draft")]


@pytest.fixture
def hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Hub:
    return Hub(tmp_path, monkeypatch)


def told(rows: list[dict[str, object]]) -> set[tuple[object, object, object]]:
    return {(r["kind"], r["number"], r["target"]) for r in rows if r["status"] == "sent"}


def withheld_rows(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    return [
        {k: v for k, v in r.items() if k != "at"} for r in rows if r["status"] == "checks-withheld"
    ]


SHAPES = {
    "main": (True, False, False),
    "one-of-two": (False, True, False),
    "every-commit": (True, True, True),
}
EVENTS = {("conflict", 7, "lead"), ("merged", 5, "lead"), ("review", 8, "enki")}


def second_read(shape: tuple[bool, bool, bool] | None) -> dict[str, Any]:
    main, first, second = shape or (False, False, False)
    pulls = (
        Open(7, OLD, mergeable="CONFLICTING", refused=first),
        Open(8, NEW, refused=second),
    )
    return answer(LATER, "SUCCESS", pulls, main_refused=main, merged=(5,))


@pytest.mark.parametrize("name", [*SHAPES, "control"])
def test_the_rest_of_a_repository_is_read_when_check_states_are_refused(
    hub: Hub, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    shape = SHAPES.get(name)
    hub.reply = answer(OLD, "SUCCESS", (Open(7, OLD), Open(8, OLD)))
    assert hub.round(capsys)[0] == 0
    hub.reply = second_read(shape)
    code, rows = hub.round(capsys)
    assert told(rows) == EVENTS
    assert {line[0] for line in hub.dms} == {"lead", "enki"}
    count = {"main": 1, "one-of-two": 1, "every-commit": 3}.get(name, 0)
    assert withheld_rows(rows) == (
        [{"event": "poll", "status": "checks-withheld", "repo": "o/n", "commits": count}]
        if shape
        else []
    )
    assert code == int(bool(shape))
    assert PRIVATE not in json.dumps(rows)
    found = hub.memory()
    assert found.repos["o/n"].merged_at == "2026-01-05T00:00:00Z"
    assert found.repos["o/n"].pulls[7].conflicted is True
    assert found.pending == ()
    assert found.faults == ({"o/n": WITHHELD_FAULT} if shape else {})


def test_a_standing_refusal_is_logged_every_run_and_fails_only_the_first(
    hub: Hub, capsys: pytest.CaptureFixture[str]
) -> None:
    hub.reply = answer(OLD, "SUCCESS", (Open(7, OLD),))
    assert hub.round(capsys)[0] == 0
    hub.reply = answer(OLD, "SUCCESS", (Open(7, OLD, refused=True),))
    codes = []
    for _ in range(3):
        code, rows = hub.round(capsys)
        codes.append(code)
        assert len(withheld_rows(rows)) == 1
    assert codes == [1, 0, 0]
    hub.reply = answer(OLD, "SUCCESS", (Open(7, OLD),))
    code, rows = hub.round(capsys)
    assert (code, withheld_rows(rows), hub.memory().faults) == (0, [], {})
    assert hub.dms == []


def test_the_baseline_read_of_a_repository_with_refused_states_is_logged_too(
    hub: Hub, capsys: pytest.CaptureFixture[str]
) -> None:
    hub.reply = answer(OLD, "SUCCESS", (Open(7, OLD, refused=True),))
    code, rows = hub.round(capsys)
    assert (code, [r["status"] for r in rows if r["repo"] == "o/n"]) == (
        1,
        ["checks-withheld", "baseline"],
    )


def reviewed_by(who: str) -> str:
    return CONFIG.replace('lead = "lead"', f'lead = "lead"\nreview = "{who}"')


def red(head: str, *, refused: bool = False, checks: str = "FAILURE") -> dict[str, Any]:
    return answer(OLD, "SUCCESS", (Open(7, head, checks, refused=refused),))


def test_a_red_head_already_told_is_neither_cleared_nor_told_again_by_an_unknown_state(
    hub: Hub, capsys: pytest.CaptureFixture[str]
) -> None:
    hub.reply = red(OLD, checks="SUCCESS")
    hub.round(capsys)
    hub.reply = red(OLD)
    assert told(hub.round(capsys)[1]) == {("red", 7, "lead")}
    hub.reply = red(OLD, refused=True)
    code, rows = hub.round(capsys)
    assert (code, told(rows)) == (1, set())
    assert hub.memory().repos["o/n"].pulls[7].red_head == OLD
    hub.reply = red(OLD)
    assert told(hub.round(capsys)[1]) == set()
    hub.reply = red(NEW, refused=True)
    assert told(hub.round(capsys)[1]) == {("review", 7, "enki")}
    hub.reply = red(NEW)
    assert told(hub.round(capsys)[1]) == {("red", 7, "lead")}
    assert [target for target, _ in hub.dms] == ["lead", "enki", "lead"]


def main_answer(main: str, checks: str, *, refused: bool = False) -> dict[str, Any]:
    return answer(main, checks, (Open(7, OLD),), main_refused=refused)


def test_a_red_default_branch_already_told_is_neither_cleared_nor_told_again(
    hub: Hub, capsys: pytest.CaptureFixture[str]
) -> None:
    hub.reply = main_answer(OLD, "SUCCESS")
    hub.round(capsys)
    hub.reply = main_answer(NEW, "FAILURE")
    assert told(hub.round(capsys)[1]) == {("red-main", None, "lead")}
    hub.reply = main_answer(NEW, "FAILURE", refused=True)
    code, rows = hub.round(capsys)
    assert (code, told(rows)) == (1, set())
    memory = hub.memory().repos["o/n"]
    assert (memory.red_main, memory.red_main_told) == (NEW, ("lead",))
    hub.reply = main_answer(NEW, "FAILURE")
    assert told(hub.round(capsys)[1]) == set()
    hub.reply = main_answer(LATER, "FAILURE", refused=True)
    assert told(hub.round(capsys)[1]) == set()
    hub.reply = main_answer(LATER, "FAILURE")
    assert told(hub.round(capsys)[1]) == {("red-main", None, "lead")}


def conflict_beside(reply: dict[str, Any], number: int = 8) -> dict[str, Any]:
    reply["data"]["repository"]["open"]["nodes"].append(
        node(Open(number, OLD, mergeable="CONFLICTING"))
    )
    return reply


BESIDE = (Open(7, OLD), Open(8, OLD))


def test_a_queued_red_notice_is_held_while_its_state_is_unknown(
    hub: Hub, capsys: pytest.CaptureFixture[str]
) -> None:
    hub.reply = answer(OLD, "SUCCESS", BESIDE)
    hub.round(capsys)
    hub.refuse = ServiceError("down")
    hub.reply = answer(OLD, "SUCCESS", (Open(7, OLD, "FAILURE"), Open(8, OLD)))
    hub.round(capsys)
    assert [n.kind for n in hub.memory().pending] == ["red"]
    hub.refuse = None
    hub.reply = answer(
        OLD, "SUCCESS", (Open(7, OLD, refused=True), Open(8, OLD, mergeable="CONFLICTING"))
    )
    code, rows = hub.round(capsys)
    assert (code, told(rows)) == (1, {("conflict", 8, "lead")})
    assert [(n.kind, n.number) for n in hub.memory().pending] == [("red", 7)]
    hub.reply = answer(OLD, "SUCCESS", (Open(7, OLD, "FAILURE"), Open(8, OLD)))
    assert told(hub.round(capsys)[1]) == {("red", 7, "lead")}
    assert hub.memory().pending == ()


def test_a_queued_red_default_branch_notice_is_held_while_its_state_is_unknown(
    hub: Hub, capsys: pytest.CaptureFixture[str]
) -> None:
    hub.reply = answer(OLD, "SUCCESS", BESIDE)
    hub.round(capsys)
    hub.refuse = ServiceError("down")
    hub.reply = answer(NEW, "FAILURE", BESIDE)
    hub.round(capsys)
    assert [n.kind for n in hub.memory().pending] == ["red-main"]
    hub.refuse = None
    hub.reply = answer(
        NEW,
        "FAILURE",
        (Open(7, OLD), Open(8, OLD, mergeable="CONFLICTING")),
        main_refused=True,
    )
    code, rows = hub.round(capsys)
    assert (code, told(rows)) == (1, {("conflict", 8, "lead")})
    assert [n.kind for n in hub.memory().pending] == ["red-main"]
    hub.reply = answer(NEW, "FAILURE", BESIDE)
    assert told(hub.round(capsys)[1]) == {("red-main", None, "lead")}
    assert hub.memory().pending == ()


def test_a_queued_maintainer_notice_is_held_while_its_state_is_unknown(
    hub: Hub, capsys: pytest.CaptureFixture[str]
) -> None:
    hub.config.write_text(reviewed_by("maintainer"))
    hub.reply = answer(OLD, "SUCCESS", (Open(7, OLD, "PENDING"), Open(8, OLD, "PENDING")))
    hub.round(capsys)
    hub.refuse = ServiceError("down")
    hub.reply = answer(OLD, "SUCCESS", (Open(7, OLD), Open(8, OLD, "PENDING")))
    hub.round(capsys)
    assert [n.kind for n in hub.memory().pending] == ["maintainer"]
    hub.refuse = None
    hub.reply = answer(
        OLD,
        "SUCCESS",
        (Open(7, OLD, refused=True), Open(8, OLD, "PENDING", mergeable="CONFLICTING")),
    )
    code, rows = hub.round(capsys)
    assert (code, told(rows)) == (1, {("conflict", 8, "lead")})
    assert hub.alerts == []
    assert [n.kind for n in hub.memory().pending] == ["maintainer"]
    hub.reply = answer(OLD, "SUCCESS", (Open(7, OLD), Open(8, OLD, "PENDING")))
    hub.round(capsys)
    assert [(room, key) for room, key, _ in hub.alerts] == [("alerts", "n-pr-7-review")]
    assert hub.memory().pending == ()


def test_an_unknown_state_asks_for_no_maintainer_review_and_blames_no_one_in_the_list(
    hub: Hub, capsys: pytest.CaptureFixture[str]
) -> None:
    hub.config.write_text(reviewed_by("author"))
    hub.reply = answer(OLD, "SUCCESS", (Open(7, OLD), Open(8, OLD)))
    hub.round(capsys)
    waiting = {row["number"]: row for row in hub.pulls_json(capsys)}
    assert [(waiting[n]["checks"], waiting[n]["waiting_for"]) for n in (7, 8)] == [
        ("passing", {"kind": "merge", "who": "lead"})
    ] * 2
    hub.reply = answer(OLD, "SUCCESS", (Open(7, OLD, refused=True), Open(8, OLD)))
    code, rows = hub.round(capsys)
    assert (code, told(rows), hub.dms) == (1, set(), [])
    waiting = {row["number"]: row for row in hub.pulls_json(capsys)}
    assert [(waiting[n]["checks"], waiting[n]["waiting_for"]) for n in (7, 8)] == [
        ("unknown", {"kind": "checks", "who": None}),
        ("passing", {"kind": "merge", "who": "lead"}),
    ]


def test_the_preview_says_so_and_fails_without_a_finding_from_the_unknown_state(
    hub: Hub, capsys: pytest.CaptureFixture[str]
) -> None:
    hub.reply = answer(OLD, "SUCCESS", (Open(7, OLD), Open(8, OLD)))
    hub.round(capsys)
    hub.reply = answer(
        LATER,
        "SUCCESS",
        (Open(7, OLD, refused=True, mergeable="CONFLICTING"), Open(8, OLD, refused=True)),
        main_refused=True,
    )
    code, rows = hub.preview(capsys)
    assert code == 1
    assert withheld_rows(rows) == [
        {"event": "poll", "status": "checks-withheld", "repo": "o/n", "commits": 2}
    ]
    assert sorted((r["kind"], r["number"]) for r in rows if r["status"] == "preview") == [
        ("conflict", 7),
        ("review", 7),
        ("review", 8),
    ]


def test_a_queued_red_default_branch_notice_for_a_replaced_commit_is_withdrawn_while_unknown(
    hub: Hub, capsys: pytest.CaptureFixture[str]
) -> None:
    hub.reply = answer(OLD, "SUCCESS", BESIDE)
    hub.round(capsys)
    hub.refuse = ServiceError("down")
    hub.reply = answer(NEW, "FAILURE", BESIDE)
    hub.round(capsys)
    assert [n.kind for n in hub.memory().pending] == ["red-main"]
    hub.refuse = None
    hub.reply = answer(LATER, "SUCCESS", BESIDE, main_refused=True)
    code, rows = hub.round(capsys)
    assert (code, told(rows), hub.memory().pending) == (1, set(), ())
    assert [r["status"] for r in rows if r["status"] == "withdrawn"] == ["withdrawn"]


def test_the_commits_counted_as_withheld_are_distinct(
    hub: Hub, capsys: pytest.CaptureFixture[str]
) -> None:
    hub.reply = answer(OLD, "SUCCESS", (Open(7, OLD), Open(8, OLD)))
    hub.round(capsys)
    hub.reply = answer(
        OLD, "SUCCESS", (Open(7, OLD, refused=True), Open(8, OLD, refused=True)), main_refused=True
    )
    assert withheld_rows(hub.round(capsys)[1])[0]["commits"] == 1
