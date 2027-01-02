import io
import json
import time
import urllib.request
from collections.abc import Callable
from contextlib import AbstractContextManager, closing
from dataclasses import replace
from pathlib import Path
from typing import IO, Any

import pytest

from slimemold.cli import main
from slimemold.commands import poll as _cmd_poll
from slimemold.commands import poll_rounds as _cmd_poll_rounds
from slimemold.diagnostics.alerts import lock
from slimemold.reviews import github
from slimemold.reviews.poll import WITHHELD, Pull, Repo, Snapshot
from slimemold.reviews.updates import (
    Entry,
    Leftover,
    Settings,
    due,
    encode,
    entry,
    leftovers,
    load,
    load_settings,
    major,
    save,
)

SETTINGS = Settings(("dependabot",))
REPO = Repo("o/n", "lead", (), "steward", ())
GREEN = Pull(
    9,
    "dependabot",
    False,
    "h",
    "SUCCESS",
    "MERGEABLE",
    frozenset(),
    (),
    title="bump the non-breaking group with 2 updates",
    paths=("uv.lock", "pyproject.toml"),
)


def found(*pulls: Pull, settings: Settings = SETTINGS) -> list[tuple[int, str]]:
    snapshot = Snapshot("m", "SUCCESS", None, pulls, ())
    return [
        (item.number, item.reason) for item in leftovers(settings, "maintainer", REPO, snapshot)
    ]


def test_a_green_update_nothing_will_merge_waits_with_its_reason() -> None:
    assert found(GREEN) == [(9, "no auto-merge")]
    assert found(replace(GREEN, title="bump widget from 1.9.3 to 2.0.0")) == [(9, "major")]
    assert found(replace(GREEN, requested=frozenset({"maintainer"}))) == [(9, "maintainer path")]
    workflow = replace(GREEN, paths=(".github/workflows/ci.yml", "uv.lock"))
    assert found(workflow) == [(9, "maintainer path")]
    assert leftovers(
        SETTINGS, "maintainer", REPO, Snapshot("m", "SUCCESS", None, (GREEN,), ())
    ) == [Leftover("o/n", 9, "no auto-merge")]


def unsure(pull: Pull, settings: Settings = SETTINGS) -> list[tuple[str, bool]]:
    snapshot = Snapshot("m", "SUCCESS", None, (pull,), ())
    listed = leftovers(settings, "maintainer", REPO, snapshot)
    return [(item.reason, item.incomplete) for item in listed]


def test_evidence_that_was_not_all_read_is_marked_and_claims_nothing() -> None:
    assert unsure(GREEN) == [("no auto-merge", False)]
    assert unsure(replace(GREEN, paths_cut=True)) == [("no auto-merge", True)]
    assert unsure(replace(GREEN, requested_cut=True)) == [("no auto-merge", True)]
    assert unsure(replace(GREEN, complete=False)) == [("no auto-merge", False)]
    major_cut = replace(GREEN, title="bump widget from 1 to 2", paths_cut=True)
    assert unsure(major_cut) == [("major", True)]
    nothing_protected = Settings(("dependabot",), ())
    assert unsure(replace(GREEN, paths_cut=True), nothing_protected) == [("no auto-merge", False)]
    seen = replace(GREEN, paths_cut=True, paths=(".github/workflows/ci.yml",))
    assert unsure(seen) == [("maintainer path", False)]
    asked = replace(GREEN, requested_cut=True, requested=frozenset({"maintainer"}))
    assert unsure(asked) == [("maintainer path", False)]


def test_a_path_on_the_protected_list_outranks_a_major_version() -> None:
    both = replace(GREEN, title="bump act from 3 to 4", paths=(".github/workflows/ci.yml",))
    assert found(both) == [(9, "maintainer path")]
    listed = Settings(("dependabot",), ("deploy/", "Justfile"))
    assert found(both, settings=listed) == [(9, "major")]
    assert found(replace(GREEN, paths=("deploy/run.sh",)), settings=listed) == [
        (9, "maintainer path")
    ]


@pytest.mark.parametrize(
    "change",
    [
        {"auto_merge": True},
        {"checks": "FAILURE"},
        {"checks": "PENDING"},
        {"draft": True},
        {"author": "dev"},
    ],
)
def test_an_update_that_is_handled_elsewhere_is_not_listed(change: dict[str, object]) -> None:
    assert found(replace(GREEN, **change)) == []  # type: ignore[arg-type]


def test_an_update_without_checks_is_never_counted_as_green() -> None:
    assert found(replace(GREEN, checks=None)) == [(9, "no checks")]
    assert found(replace(GREEN, checks=None, auto_merge=True)) == [(9, "no checks")]


@pytest.mark.parametrize("auto_merge", [False, True])
def test_an_update_whose_checks_are_unknown_is_not_listed_as_anything(auto_merge: bool) -> None:
    assert found(replace(GREEN, checks=WITHHELD, auto_merge=auto_merge)) == []


@pytest.mark.parametrize(
    ("title", "is_major"),
    [
        ("bump widget from 1.9.3 to 2.0.0", True),
        ("chore(deps): bump actions/checkout from v6 to v7", True),
        ("build(deps-dev): bump lefthook from 2.2.4 to 2.3.1 in the non-breaking group", False),
        ("bump widget from 1.9.3 to 1.10.0", False),
        ("bump the non-breaking group with 2 updates", False),
        ("update something by hand", False),
    ],
)
def test_a_major_update_is_told_from_the_versions_in_its_title(title: str, is_major: bool) -> None:
    assert major(title) is is_major


def test_settings_come_from_their_own_file_and_default_the_protected_paths(
    tmp_path: Path,
) -> None:
    path = tmp_path / "updates.toml"
    assert load_settings(path) is None
    path.write_text('bots = ["dependabot"]\n')
    assert load_settings(path) == Settings(("dependabot",), (".github/workflows/",))
    path.write_text('bots = ["dependabot", "renovate"]\nprotected = ["deploy/"]\n')
    assert load_settings(path) == Settings(("dependabot", "renovate"), ("deploy/",))


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("bots = []\n", "bots: expected at least one login"),
        ('bots = "dependabot"\n', "bots: expected a list of texts"),
        ('bots = ["dependabot"]\nprotected = [1]\n', "protected: expected a list of texts"),
        ('bots = ["dependabot"]\nlater = true\n', "unknown keys: later"),
        ("protected = []\n", "bots: expected a list of texts"),
    ],
)
def test_wrong_settings_are_refused_with_their_key(tmp_path: Path, text: str, message: str) -> None:
    path = tmp_path / "updates.toml"
    path.write_text(text)
    with pytest.raises(ValueError, match=message):
        load_settings(path)


CONFIG = (
    'dev = "dev"\nreview = "rev"\nmaintainer = "maintainer"\nalerts_room = "alerts"\n'
    '[reviewers]\nlead = ["alder"]\n[repo."o/n"]\nlead = "lead"\n'
)


def preview(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> tuple[int, list[dict[str, object]], str]:
    (tmp_path / "poll.toml").write_text(CONFIG)
    red = Pull(3, "dev", False, "h", "FAILURE", "MERGEABLE", frozenset(), ())
    major_update = replace(GREEN, number=11, title="bump widget from 1.9.3 to 2.0.0")
    snapshot = Snapshot("m", "SUCCESS", None, (red, GREEN, major_update), ())
    monkeypatch.setattr(_cmd_poll, "fetch", lambda slug, token: snapshot)
    monkeypatch.setattr(_cmd_poll, "fetch_with_updates", lambda slug, token: snapshot)
    monkeypatch.setenv("GH_TOKEN_O", "secret")
    code = main(["poll", "--config", str(tmp_path / "poll.toml")])
    printed = capsys.readouterr()
    return code, [json.loads(line) for line in printed.out.splitlines()], printed.err


def test_the_preview_lists_waiting_updates_once_their_file_exists(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    code, lines, _ = preview(tmp_path, capsys, monkeypatch)
    assert (code, [line["kind"] for line in lines]) == (0, ["red"])
    (tmp_path / "updates.toml").write_text('bots = ["dependabot"]\n')
    code, lines, _ = preview(tmp_path, capsys, monkeypatch)
    assert code == 0
    assert [
        {k: line[k] for k in ("kind", "repo", "number", "reason", "incomplete", "to")}
        for line in lines[1:]
    ] == [
        {
            "kind": "update",
            "repo": "o/n",
            "number": 9,
            "reason": "no auto-merge",
            "incomplete": False,
            "to": [],
        },
        {
            "kind": "update",
            "repo": "o/n",
            "number": 11,
            "reason": "major",
            "incomplete": False,
            "to": [],
        },
    ]
    assert lines[0]["kind"] == "red"
    assert "bump" not in json.dumps(lines)


def test_the_preview_refuses_a_wrong_updates_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "updates.toml").write_text("bots = []\n")
    code, lines, err = preview(tmp_path, capsys, monkeypatch)
    assert (code, lines) == (1, [])
    assert "bots: expected at least one login" in err


def answer() -> bytes:
    whole = {"hasNextPage": False}
    update = {
        "number": 9,
        "isDraft": False,
        "headRefOid": "h",
        "mergeable": "MERGEABLE",
        "title": "bump widget from 1 to 2",
        "body": None,
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-01-01T00:00:00Z",
        "autoMergeRequest": None,
        "files": {"pageInfo": whole, "nodes": [{"path": "uv.lock"}]},
        "author": {"login": "dependabot"},
        "reviewRequests": {"pageInfo": whole, "nodes": []},
        "latestReviews": {"pageInfo": whole, "nodes": []},
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "oid": "h",
                        "statusCheckRollup": {"state": "SUCCESS"},
                        "checkSuites": {"nodes": []},
                    }
                }
            ]
        },
    }
    head: dict[str, object] = {
        "oid": "m",
        "statusCheckRollup": None,
        "checkSuites": {"nodes": []},
        "associatedPullRequests": {"nodes": []},
    }
    repository = {
        "defaultBranchRef": {"target": head},
        "open": {"pageInfo": whole, "nodes": [update]},
        "merged": {"pageInfo": whole, "nodes": []},
        "closed": {"pageInfo": whole, "nodes": []},
        "releases": {"nodes": []},
    }
    return json.dumps({"data": {"repository": repository}}).encode()


@pytest.mark.parametrize(
    "case",
    [
        (False, False, [False]),
        (True, False, [True]),
        (True, True, [False, True]),
        (False, True, [False]),
    ],
)
def test_update_fields_are_asked_for_only_when_enabled_and_never_by_the_poll_itself(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[bool, bool, list[bool]],
) -> None:
    enabled, apply, asks_for_files = case
    (tmp_path / "poll.toml").write_text(CONFIG)
    if enabled:
        (tmp_path / "updates.toml").write_text('bots = ["dependabot"]\n')
    queries: list[str] = []

    def opened(request: urllib.request.Request, timeout: float) -> object:
        queries.append(json.loads(request.data)["query"])  # type: ignore[arg-type]
        return closing(io.BytesIO(answer()))

    monkeypatch.setattr(urllib.request, "urlopen", opened)
    monkeypatch.setenv("GH_TOKEN_O", "secret")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    args = ["poll", "--config", str(tmp_path / "poll.toml"), "--state-dir", str(tmp_path / "state")]
    assert main([*args, "--apply"] if apply else args) == 0
    assert ["files(" in query for query in queries] == asks_for_files
    kinds = [json.loads(line).get("kind") for line in capsys.readouterr().out.splitlines()]
    assert kinds.count("update") == int(enabled and not apply)


MAJOR = replace(GREEN, number=11, title="bump widget from 1.9.3 to 2.0.0")
OTHER = Repo("o/other", "lead", (), "steward", ())


def test_a_repository_is_listed_with_what_waits_and_whether_all_was_seen() -> None:
    pulls = (GREEN, replace(MAJOR, paths_cut=True))
    whole = Snapshot("m", "SUCCESS", None, pulls, ())
    assert entry(SETTINGS, "maintainer", REPO, lambda repo: whole, 1000) == (
        Entry(1000, (Leftover("o/n", 9, "no auto-merge"), Leftover("o/n", 11, "major", True))),
        None,
        whole,
    )
    more = replace(Snapshot("m", "SUCCESS", None, (), ()), truncated=True)
    assert entry(SETTINGS, "maintainer", REPO, lambda repo: more, 1000) == (
        Entry(1000, (), cut=True),
        None,
        more,
    )


@pytest.mark.parametrize("error", [ValueError("no token"), OSError("down"), RuntimeError("cut")])
def test_a_repository_that_cannot_be_read_is_recorded_and_logged(error: Exception) -> None:
    def read(repo: Repo) -> Snapshot:
        raise error

    assert entry(SETTINGS, "maintainer", REPO, read, 1000) == (
        Entry(1000, None),
        {"event": "poll", "status": "updates-unread", "repo": "o/n", "error": str(error)},
        None,
    )


def test_the_repository_read_longest_ago_is_due_once_an_hour_has_passed() -> None:
    assert due({}, (REPO, OTHER), 5000) is REPO
    assert due({"o/n": Entry(4000, ())}, (REPO, OTHER), 5000) is OTHER
    both = {"o/n": Entry(4000, ()), "o/other": Entry(1000, None)}
    assert due(both, (REPO, OTHER), 4599) is None
    assert due(both, (REPO, OTHER), 4600) is OTHER
    assert due({**both, "o/other": Entry(4500, ())}, (REPO, OTHER), 7600) is REPO


def test_the_list_survives_the_file(tmp_path: Path) -> None:
    path = tmp_path / "updates.json"
    assert load(path, SETTINGS) == {}
    listing = {
        "o/n": Entry(1000, (Leftover("o/n", 11, "major", True),), cut=True),
        "o/other": Entry(2000, None),
    }
    save(path, listing, SETTINGS)
    assert load(path, SETTINGS) == listing


def stored(change: Callable[[dict[str, Any]], None]) -> str:
    data: dict[str, Any] = json.loads(
        json.dumps(encode({"o/n": Entry(1000, (Leftover("o/n", 11, "major"),))}, SETTINGS))
    )
    change(data)
    return json.dumps(data)


@pytest.mark.parametrize(
    "change",
    [
        lambda data: data.update(version=1),
        lambda data: data.update(bots=["renovate"]),
        lambda data: data.update(protected=[]),
        lambda data: data.pop("bots"),
        lambda data: data.update(repos=[]),
        lambda data: data["repos"]["o/n"].update(at="1000"),
        lambda data: data["repos"]["o/n"].update(at=-1),
        lambda data: data["repos"]["o/n"].update(cut=1),
        lambda data: data["repos"]["o/n"].update(later=True),
        lambda data: data["repos"]["o/n"].update(waiting={}),
        lambda data: data["repos"]["o/n"]["waiting"][0].update(number=10**30),
        lambda data: data["repos"]["o/n"]["waiting"][0].update(number=True),
        lambda data: data["repos"]["o/n"]["waiting"][0].update(number=0),
        lambda data: data["repos"]["o/n"]["waiting"][0].update(reason="look here: http://x"),
        lambda data: data["repos"]["o/n"]["waiting"][0].update(incomplete="no"),
        lambda data: data["repos"]["o/n"]["waiting"][0].update(title="x"),
        lambda data: data["repos"]["o/n"].update(waiting=["text"]),
    ],
)
def test_a_list_with_anything_unexpected_in_it_reads_as_empty(
    tmp_path: Path, change: Callable[[dict[str, Any]], None]
) -> None:
    path = tmp_path / "updates.json"
    path.write_text(stored(change))
    assert load(path, SETTINGS) == {}
    path.write_text(stored(lambda data: None))
    assert load(path, SETTINGS) == {"o/n": Entry(1000, (Leftover("o/n", 11, "major"),))}


TWO = CONFIG + '[repo."o/m"]\nlead = "lead"\n'


class Scheduled:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root, self.now, self.queries = tmp_path, [10_000.0], []  # type: ignore[var-annotated]
        self.replies: dict[str, bytes] = {}
        (tmp_path / "poll.toml").write_text(TWO)
        (tmp_path / "updates.toml").write_text('bots = ["dependabot"]\n')
        monkeypatch.setattr(urllib.request, "urlopen", self.opened)
        monkeypatch.setattr(time, "time", lambda: self.now[0])
        monkeypatch.setenv("GH_TOKEN_O", "secret")
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    def opened(self, request: urllib.request.Request, timeout: float) -> object:
        asked = json.loads(request.data)  # type: ignore[arg-type]
        kind = "update" if "files(" in asked["query"] else "poll"
        self.queries.append((kind, asked["variables"]["name"]))
        return closing(
            io.BytesIO(self.replies.get(f"{kind}:{asked['variables']['name']}", answer()))
        )

    def run(self) -> tuple[int, list[tuple[str, str]]]:
        del self.queries[:]
        args = ["poll", "--apply", "--config", str(self.root / "poll.toml")]
        code = main([*args, "--state-dir", str(self.root / "state")])
        queries = list(self.queries)
        if len(queries) >= 2 and all(kind == "poll" for kind, _ in queries[:2]):
            queries[:2] = sorted(queries[:2])
        return code, queries

    def listed(self) -> dict[str, Entry]:
        return load(self.root / "state/updates.json", SETTINGS)


@pytest.fixture
def scheduled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Scheduled:
    return Scheduled(tmp_path, monkeypatch)


BOTH = [("poll", "m"), ("poll", "n")]


def test_each_scheduled_poll_reads_the_updates_of_one_repository_that_is_due(
    scheduled: Scheduled,
) -> None:
    assert scheduled.run() == (0, [*BOTH, ("update", "n")])
    assert scheduled.listed() == {"o/n": Entry(10_000, (Leftover("o/n", 9, "major"),))}
    scheduled.now[0] = 10_300
    assert scheduled.run() == (0, [*BOTH, ("update", "m")])
    assert list(scheduled.listed()) == ["o/n", "o/m"]
    scheduled.now[0] = 10_600
    assert scheduled.run() == (0, BOTH)
    scheduled.now[0] = 13_600
    assert scheduled.run() == (0, [*BOTH, ("update", "n")])
    assert scheduled.listed()["o/n"].at == 13_600


def test_updates_that_cannot_be_read_or_kept_never_change_the_polls_result(
    scheduled: Scheduled, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = json.dumps({"errors": [{"message": "files"}], "data": None}).encode()
    scheduled.replies["update:n"] = broken
    assert scheduled.run() == (0, [*BOTH, ("update", "n")])
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(line["status"], line.get("repo")) for line in lines] == [
        ("baseline", "o/n"),
        ("baseline", "o/m"),
        ("updates-unread", "o/n"),
    ]
    assert scheduled.listed() == {"o/n": Entry(10_000, None)}
    (scheduled.root / "state/updates.json").unlink()
    (scheduled.root / "state/updates.json").mkdir()
    scheduled.now[0] = 10_300
    code, _ = scheduled.run()
    said = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert (code, [line["status"] for line in said]) == (0, ["updates-unread"])
    assert (scheduled.root / "state/poll.json").exists()


def test_a_wrong_updates_file_is_reported_and_the_poll_goes_on(
    scheduled: Scheduled, capsys: pytest.CaptureFixture[str]
) -> None:
    (scheduled.root / "updates.toml").write_text("bots = []\n")
    assert scheduled.run() == (0, BOTH)
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert lines[-1]["status"] == "updates-unread"
    assert "bots: expected at least one login" in lines[-1]["error"]


def test_switching_updates_off_removes_the_list(scheduled: Scheduled) -> None:
    assert scheduled.run()[0] == 0
    assert scheduled.listed() != {}
    (scheduled.root / "updates.toml").unlink()
    assert scheduled.run() == (0, BOTH)
    assert not (scheduled.root / "state/updates.json").exists()


def test_a_repository_taken_out_of_the_config_leaves_the_list(scheduled: Scheduled) -> None:
    scheduled.run()
    scheduled.now[0] = 10_300
    scheduled.run()
    (scheduled.root / "poll.toml").write_text(CONFIG)
    scheduled.now[0] = 13_700
    assert scheduled.run() == (0, [("poll", "n"), ("update", "n")])
    assert list(scheduled.listed()) == ["o/n"]


def test_the_list_is_not_read_when_too_little_of_the_polls_time_is_left(
    scheduled: Scheduled, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_cmd_poll_rounds, "POLL_SECONDS", github.TIMEOUT - 1)
    assert scheduled.run() == (0, BOTH)
    assert scheduled.listed() == {}


def test_the_list_is_read_after_the_polls_lock_is_free(
    scheduled: Scheduled, monkeypatch: pytest.MonkeyPatch
) -> None:
    held: list[bool] = []
    real = github.fetch_with_updates

    def fetching(slug: str, token: str) -> Snapshot:
        try:
            with lock(scheduled.root / "state/poll.lock"):
                held.append(False)
        except BlockingIOError:
            held.append(True)
        return real(slug, token)

    monkeypatch.setattr("slimemold.commands.poll.fetch_with_updates", fetching)
    assert scheduled.run()[0] == 0
    assert held == [False]


def test_update_turn_is_reserved_in_the_order_ordinary_rounds_were_saved(
    scheduled: Scheduled,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reserved = []

    def acquire(path: Path) -> AbstractContextManager[IO[str]]:
        if path.name == "updates.lock":
            with pytest.raises(BlockingIOError), lock(path.with_name("poll.lock")):
                pass
            reserved.append(path.with_name("poll.json").is_file())
        return lock(path)

    monkeypatch.setattr(_cmd_poll, "alerts_lock", acquire)
    assert scheduled.run() == (0, [*BOTH, ("update", "n")])
    assert reserved == [True]


def test_a_second_run_does_not_read_updates_while_another_is_at_it(
    scheduled: Scheduled, capsys: pytest.CaptureFixture[str]
) -> None:
    (scheduled.root / "state").mkdir()
    with lock(scheduled.root / "state/updates.lock"):
        assert scheduled.run() == (0, BOTH)
    said = [json.loads(line)["status"] for line in capsys.readouterr().out.splitlines()]
    assert said == ["baseline", "baseline"]
    assert scheduled.listed() == {}
    assert scheduled.run() == (0, [*BOTH, ("update", "n")])


def test_a_list_that_cannot_be_read_is_kept_and_reported_not_replaced(
    scheduled: Scheduled, capsys: pytest.CaptureFixture[str]
) -> None:
    scheduled.run()
    scheduled.now[0] = 10_300
    scheduled.run()
    path = scheduled.root / "state/updates.json"
    before = path.read_bytes()
    path.chmod(0)
    capsys.readouterr()
    scheduled.now[0] = 13_700
    code, queries = scheduled.run()
    unreadable = load(path, SETTINGS)
    path.chmod(0o600)
    assert unreadable == {}
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert (code, queries, [line["status"] for line in lines]) == (0, BOTH, ["updates-unread"])
    assert path.read_bytes() == before
    assert list(scheduled.listed()) == ["o/n", "o/m"]


def test_a_damaged_list_is_started_again(scheduled: Scheduled) -> None:
    (scheduled.root / "state").mkdir()
    (scheduled.root / "state/updates.json").write_text("{")
    assert scheduled.run() == (0, [*BOTH, ("update", "n")])
    assert list(scheduled.listed()) == ["o/n"]


def test_a_list_with_bytes_that_are_not_text_is_started_again(scheduled: Scheduled) -> None:
    (scheduled.root / "state").mkdir()
    path = scheduled.root / "state/updates.json"
    path.write_bytes(b"\xff\xfe{")
    assert load(path, SETTINGS) == {}
    assert scheduled.run() == (0, [*BOTH, ("update", "n")])
    assert list(scheduled.listed()) == ["o/n"]


@pytest.mark.parametrize("later", [None, 'bots = ["renovate"]\n'])
def test_updates_read_while_the_settings_changed_are_not_kept(
    scheduled: Scheduled, monkeypatch: pytest.MonkeyPatch, later: str | None
) -> None:
    real = github.fetch_with_updates
    switch = scheduled.root / "updates.toml"

    def fetching(slug: str, token: str) -> Snapshot:
        found = real(slug, token)
        if later is None:
            switch.unlink()
        else:
            switch.write_text(later)
        return found

    monkeypatch.setattr("slimemold.commands.poll.fetch_with_updates", fetching)
    assert scheduled.run() == (0, [*BOTH, ("update", "n")])
    assert not (scheduled.root / "state/updates.json").exists()


def test_switching_off_waits_for_a_run_that_is_reading_and_then_removes_the_list(
    scheduled: Scheduled,
) -> None:
    scheduled.run()
    path = scheduled.root / "state/updates.json"
    (scheduled.root / "updates.toml").unlink()
    with lock(scheduled.root / "state/updates.lock"):
        assert scheduled.run() == (0, BOTH)
        assert path.exists()
    assert scheduled.run() == (0, BOTH)
    assert not path.exists()


def test_a_list_read_under_other_settings_is_not_reported(scheduled: Scheduled) -> None:
    scheduled.run()
    assert list(scheduled.listed()) == ["o/n"]
    other = Settings(("renovate",))
    assert load(scheduled.root / "state/updates.json", other) == {}
