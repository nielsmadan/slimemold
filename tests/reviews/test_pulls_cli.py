import copy
import io
import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from reviews.test_github import REPLY
from reviews.test_poll_send import MAIN_HEAD, World, lines
from slimemold import cli
from slimemold.commands import common as _cmd_common
from slimemold.commands import poll as _cmd_poll
from slimemold.reviews import github, poll_memory, pull_list
from slimemold.reviews.github import URL, Unreachable
from slimemold.reviews.poll import Closed, Listed, Merge, Pull, Snapshot
from slimemold.scheduler.clock_io import Services

CONFIG = """
dev = "dev"
maintainer = "keeper"
alerts_room = "alerts"

[repo."o/read"]
lead = "lead-r"
review = "author"

[repo."o/failed"]
lead = "lead-f"
review = "maintainer"
"""
LATER = '[repo."o/never"]\nlead = "lead-n"\nreview = "author"\n'
HEAD = "c" * 40
STARTED = int(time.time())


def ago(hours: float) -> str:
    return f"{datetime.fromtimestamp(STARTED - hours * 3600, UTC):%Y-%m-%dT%H:%M:%SZ}"


def listed(title: str, **more: str) -> Listed:
    return Listed(title, None, ago(30), ago(5), **more)


def opened(number: int, title: str, **changes: object) -> Pull:
    base = Pull(number, "dev", False, HEAD, "SUCCESS", "MERGEABLE", frozenset(), ())
    return replace(base, listed=listed(title), **changes)  # type: ignore[arg-type]


class Fleet(World):
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(tmp_path, monkeypatch)
        self.config.write_text(CONFIG)
        self.down: set[str] = set()
        self.unlisted: set[str] = set()
        self.read: dict[str, Snapshot] = {
            "o/read": Snapshot(
                MAIN_HEAD,
                "SUCCESS",
                None,
                (
                    opened(12, "Add the list", checks="PENDING"),
                    opened(11, "Bump a tool", author="dependabot[bot]"),
                    opened(10, "Draft idea", draft=True, mergeable="CONFLICTING"),
                ),
                (
                    Merge(
                        9,
                        "dev",
                        ago(6),
                        listed=listed(
                            "Ship it",
                            closed=ago(6),
                            head=HEAD,
                            merged_by="dev",
                        ),
                    ),
                ),
                closed=(
                    Closed(
                        8,
                        "dev",
                        listed(
                            "Try another way",
                            closed=ago(7),
                            closed_by="dev",
                            comment="Replaced by #12.",
                        ),
                    ),
                ),
            ),
            "o/failed": Snapshot(MAIN_HEAD, "SUCCESS", None, (opened(4, "Guarded change"),), ()),
        }

    def fetch(  # noqa: PLR0913
        self,
        slug: str,
        token: str,
        since: str | None = None,
        expired: Callable[[], bool] = lambda: False,
        *,
        label: str | None = None,
        listing: bool = False,
    ) -> Snapshot:
        if slug in self.down:
            raise Unreachable("fixture outage")
        whole = listing and slug not in self.unlisted
        return replace(self.read[slug], has_listing=whole, releases=() if whole else None)

    def show(self, *more: str) -> int:
        return cli.main(
            ["pulls", "--json", "--config", str(self.config), "--state-dir", str(self.state), *more]
        )


@pytest.fixture
def fleet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fleet:
    monkeypatch.setenv("GH_TOKEN_O", "secret")
    return Fleet(tmp_path, monkeypatch)


def document(fleet: Fleet, capsys: pytest.CaptureFixture[str]) -> dict[str, object]:
    capsys.readouterr()
    assert fleet.show() == 0
    printed = capsys.readouterr()
    assert printed.err == ""
    found: dict[str, object] = json.loads(printed.out)
    return found


def test_the_list_shows_a_complete_a_failed_and_a_never_read_repository(
    fleet: Fleet, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "time", lambda: STARTED)
    assert fleet.run() == 0
    first = document(fleet, capsys)
    first_read = {r["repo"]: r["read_at"] for r in first["repos"]}  # type: ignore[attr-defined]
    fleet.down.add("o/failed")
    monkeypatch.setattr(time, "time", lambda: STARTED + 300)
    assert fleet.run() == 0
    fleet.config.write_text(CONFIG + LATER)
    shown = document(fleet, capsys)
    assert (shown["schema_version"], shown["maintainer"], shown["warnings"]) == (1, "keeper", [])
    repos = {r["repo"]: r for r in shown["repos"]}  # type: ignore[attr-defined]
    assert list(repos) == ["o/read", "o/failed", "o/never"]
    assert repos["o/read"]["complete"] is True
    assert (first_read["o/read"], repos["o/read"]["read_at"]) == (STARTED, STARTED + 300)
    assert [
        (p["number"], p["state"], p["agent"], p["checks"], p["conflict"], p["waiting_for"])
        for p in repos["o/read"]["pulls"]
    ] == [
        (12, "open", "lead-r", "running", False, {"kind": "checks", "who": None}),
        (10, "draft", "lead-r", "passing", True, {"kind": "conflict", "who": "lead-r"}),
        (9, "merged", "lead-r", "none", None, {"kind": "nothing", "who": None}),
        (8, "closed", "lead-r", "none", None, {"kind": "nothing", "who": None}),
    ]
    assert repos["o/read"]["pulls"][3]["closing_comment"] == "Replaced by #12."
    assert (repos["o/failed"]["complete"], repos["o/failed"]["read_at"]) == (
        False,
        first_read["o/failed"],
    )
    assert [(p["number"], p["waiting_for"]) for p in repos["o/failed"]["pulls"]] == [
        (4, {"kind": "maintainer", "who": "keeper"})
    ]
    assert repos["o/never"] == {
        "repo": "o/never",
        "read_at": None,
        "complete": False,
        "history_since": None,
        "pulls": [],
    }
    assert repos["o/read"]["history_since"] == STARTED + 300 - pull_list.WINDOW


def waiting(fleet: Fleet, capsys: pytest.CaptureFixture[str]) -> dict[int, object]:
    assert fleet.run() == 0
    repos = {repo["repo"]: repo for repo in document(fleet, capsys)["repos"]}  # type: ignore[attr-defined]
    return {found["number"]: found["waiting_for"] for found in repos["o/failed"]["pulls"]}


def test_the_list_gives_a_conflicted_pull_request_to_its_agent_until_github_reports_it_gone(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    def read(*found: Pull) -> None:
        fleet.read["o/failed"] = Snapshot(MAIN_HEAD, "SUCCESS", None, found, ())

    held = {"kind": "conflict", "who": "lead-f"}
    ready = {"kind": "maintainer", "who": "keeper"}
    clean = opened(5, "Clean change")
    read(opened(4, "Guarded change", mergeable="CONFLICTING"), clean)
    assert waiting(fleet, capsys) == {4: held, 5: ready}
    read(opened(4, "Guarded change", mergeable="UNKNOWN"), clean)
    for _ in range(3):
        assert waiting(fleet, capsys) == {4: held, 5: ready}
    read(opened(4, "Guarded change"), clean)
    assert waiting(fleet, capsys) == {4: ready, 5: ready}


def round_of(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> tuple[int, list[dict[str, object]]]:
    capsys.readouterr()
    code = fleet.run()
    return code, [{k: v for k, v in line.items() if k != "at"} for line in lines(capsys)]


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(("save", OSError("fixture disk full")), id="disk-full"),
        pytest.param(("refreshed", KeyError("fixture bad value")), id="bad-value"),
        pytest.param(("previous", RuntimeError("fixture lock")), id="lock"),
    ],
)
def test_a_list_that_cannot_be_written_changes_nothing_the_poll_does(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: tuple[str, Exception],
) -> None:
    monkeypatch.setenv("GH_TOKEN_O", "secret")
    (tmp_path / "kept").mkdir()
    (tmp_path / "broken").mkdir()
    kept = Fleet(tmp_path / "kept", monkeypatch)
    broken = Fleet(tmp_path / "broken", monkeypatch)
    rounds: dict[str, list[tuple[int, list[dict[str, object]]]]] = {"kept": [], "broken": []}
    for name, fleet in (("kept", kept), ("broken", broken)):
        monkeypatch.setattr(_cmd_poll, "fetch", fleet.fetch)
        monkeypatch.setattr(_cmd_common, "send", fleet.send)
        monkeypatch.setattr(Services, "board", fleet.board)
        with monkeypatch.context() as patch:
            if fleet is broken:
                function, error = failure

                def refuse(*_: object, error: Exception = error) -> None:
                    raise error

                patch.setattr(pull_list, function, refuse)
            rounds[name].append(round_of(fleet, capsys))
            fleet.read["o/read"] = replace(
                fleet.read["o/read"], pulls=(opened(12, "Add the list", checks="FAILURE"),)
            )
            rounds[name].append(round_of(fleet, capsys))
    unsaved = [
        [line for line in found if line["status"] == "pulls-error"] for _, found in rounds["broken"]
    ]
    assert [len(found) for found in unsaved] == [1, 1]
    assert "fixture" in str(unsaved[0][0]["error"])
    assert [
        (code, [line for line in found if line["status"] != "pulls-error"])
        for code, found in rounds["broken"]
    ] == rounds["kept"]
    assert [code for code, _ in rounds["kept"]] == [0, 0]
    assert any(line.get("kind") == "red" for line in rounds["kept"][1][1])
    assert broken.dms == kept.dms != []
    assert (broken.state / poll_memory.NAME).read_bytes() == (
        kept.state / poll_memory.NAME
    ).read_bytes()
    assert not (broken.state / pull_list.NAME).exists()
    assert (kept.state / pull_list.NAME).exists()


def test_a_listing_the_query_could_not_read_is_reported_once_per_round(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    fleet.unlisted.update({"o/read", "o/failed"})
    code, found = round_of(fleet, capsys)
    assert code == 0
    assert [line for line in found if line["status"] == "listing-unread"] == [
        {"event": "poll", "status": "listing-unread", "repos": ["o/failed", "o/read"]}
    ]
    shown = document(fleet, capsys)
    assert [(r["read_at"], r["complete"]) for r in shown["repos"]] == [(None, False), (None, False)]  # type: ignore[attr-defined]


EARLIER_MEMORY = {
    "version": 1,
    "repos": {
        "o/read": {
            "red_main": None,
            "merged_at": "2026-01-01T00:00:00Z",
            "pulls": {"12": {"agent": "lead-r", "red_head": "e" * 40, "unclaimed": 0}},
            "red_main_told": [],
        }
    },
    "turns": {"lead-r": 2},
    "pending": [],
    "resume": None,
    "unreachable_since": None,
    "outage_told": False,
    "faults": {},
}


def test_the_poll_memory_and_the_list_live_side_by_side(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet.state.mkdir(parents=True)
    (fleet.state / poll_memory.NAME).write_text(json.dumps(EARLIER_MEMORY))
    monkeypatch.setattr(time, "time", lambda: STARTED)
    assert fleet.run() == 0
    saved = json.loads((fleet.state / poll_memory.NAME).read_text())
    assert saved.keys() == EARLIER_MEMORY.keys()
    assert saved["turns"] == {"lead-r": 2}
    assert saved["repos"]["o/read"]["pulls"]["12"]["agent"] == "lead-r"
    first = pull_list.load(fleet.state / pull_list.NAME, "dev")
    assert first is not None
    monkeypatch.setattr(time, "time", lambda: STARTED + 300)
    assert fleet.run() == 0
    second = pull_list.load(fleet.state / pull_list.NAME, "dev")
    assert second is not None
    assert {slug: entry.read_at for slug, entry in second.items()} == {
        "o/read": STARTED + 300,
        "o/failed": STARTED + 300,
    }
    assert {slug: entry.pulls for slug, entry in second.items()} == {
        slug: entry.pulls for slug, entry in first.items()
    }


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(
            '{"version": 2, "dev": "dev", "label": null, "repos": {"o/read": {"later": true}}}',
            id="future-schema",
        ),
        pytest.param('{"version": 1, "repos": {"o/read": {', id="damaged"),
    ],
)
def test_a_list_from_a_later_build_or_a_damaged_one_reads_as_absent(
    fleet: Fleet, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    assert fleet.run() == 0
    path = fleet.state / pull_list.NAME
    path.write_text(text)
    capsys.readouterr()
    assert fleet.show() == 1
    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err == f"slimemold pulls: {path}: unreadable pull request list\n"
    assert fleet.run() == 0
    assert [r["complete"] for r in document(fleet, capsys)["repos"]] == [True, True]  # type: ignore[attr-defined]


def test_the_command_says_why_it_has_nothing_to_show(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    assert fleet.show() == 1
    printed = capsys.readouterr()
    assert (printed.out, printed.err.count("\n")) == ("", 1)
    assert "no pull request list yet" in printed.err
    fleet.config.unlink()
    assert fleet.show() == 1
    assert "the poll is off" in capsys.readouterr().err


def test_a_list_kept_for_another_dev_account_is_rebuilt(
    fleet: Fleet, capsys: pytest.CaptureFixture[str]
) -> None:
    assert fleet.run() == 0
    fleet.config.write_text(CONFIG.replace('dev = "dev"', 'dev = "dev-two"'))
    capsys.readouterr()
    assert fleet.show() == 1
    printed = capsys.readouterr()
    assert (printed.out, printed.err.count("\n")) == ("", 1)
    assert "written for another account" in printed.err
    assert fleet.run() == 0
    shown = document(fleet, capsys)
    assert [(r["repo"], r["pulls"]) for r in shown["repos"]] == [("o/read", []), ("o/failed", [])]  # type: ignore[attr-defined]


def answering(head: str, refuse: Callable[[str], bool]) -> Callable[..., object]:
    def opened(request: urllib.request.Request, timeout: float) -> object:
        query = json.loads(request.data)["query"]  # type: ignore[arg-type]
        if refuse(query):
            with closing(
                urllib.error.HTTPError(URL, 504, "Gateway Timeout", Message(), io.BytesIO())
            ) as error:
                raise error
        reply: Any = copy.deepcopy(REPLY)
        pulled = reply["data"]["repository"]["open"]["nodes"][0]
        pulled["headRefOid"] = head
        pulled["commits"]["nodes"][0]["commit"]["oid"] = head
        return closing(io.BytesIO(json.dumps(reply).encode()))

    return opened


@pytest.mark.parametrize("label", [None, "Pat"])
def test_a_listing_github_fails_to_answer_leaves_the_poll_s_findings_as_they_were(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    label: str | None,
) -> None:
    monkeypatch.setenv("GH_TOKEN_O", "secret")
    found: dict[str, list[tuple[int, list[dict[str, object]]]]] = {}
    for name in ("today", "listing"):
        (tmp_path / name).mkdir()
        fleet = Fleet(tmp_path / name, monkeypatch)
        if label:
            fleet.config.with_name("reviewed-merges.toml").write_text(
                f'maintainer_label = "{label}"'
            )
        monkeypatch.setattr(_cmd_common, "send", fleet.send)
        monkeypatch.setattr(Services, "board", fleet.board)

        def today(*args: object, listing: bool, **more: object) -> object:
            return github.fetch(*args, **more)  # type: ignore[arg-type]

        monkeypatch.setattr(_cmd_poll, "fetch", today if name == "today" else github.fetch)
        found[name] = []
        for head in ("h1", "h2"):
            monkeypatch.setattr(
                urllib.request, "urlopen", answering(head, lambda q: "closed:" in q)
            )
            code, lines = round_of(fleet, capsys)
            found[name].append(
                (code, [line for line in lines if line["status"] != "listing-unread"])
            )
    assert found["listing"] == found["today"]
    assert any(line.get("kind") == "red" for line in found["today"][1][1])
