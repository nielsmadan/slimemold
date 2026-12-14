import io
import json
import time
import urllib.request
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from slimemold import cli
from slimemold.cli import main
from slimemold.poll import Pull, Repo, Snapshot
from slimemold.updates import (
    Leftover,
    Listing,
    Settings,
    gather,
    leftovers,
    load,
    load_settings,
    major,
    save,
    stale,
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
    monkeypatch.setattr(cli, "fetch", lambda slug, token: snapshot)
    monkeypatch.setattr(cli, "fetch_with_updates", lambda slug, token: snapshot)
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
        "autoMergeRequest": None,
        "files": {"pageInfo": whole, "nodes": [{"path": "uv.lock"}]},
        "author": {"login": "dependabot"},
        "reviewRequests": {"pageInfo": whole, "nodes": []},
        "latestReviews": {"pageInfo": whole, "nodes": []},
        "commits": {"nodes": [{"commit": {"oid": "h", "statusCheckRollup": {"state": "SUCCESS"}}}]},
    }
    head: dict[str, object] = {
        "oid": "m",
        "statusCheckRollup": None,
        "associatedPullRequests": {"nodes": []},
    }
    repository = {
        "defaultBranchRef": {"target": head},
        "open": {"pageInfo": whole, "nodes": [update]},
        "merged": {"pageInfo": whole, "nodes": []},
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


def test_the_list_names_what_waits_per_repository_and_what_could_not_be_read() -> None:
    def read(repo: Repo) -> Snapshot:
        if repo is OTHER:
            raise ValueError("unexpected answer from GitHub: KeyError")
        return Snapshot("m", "SUCCESS", None, (GREEN, replace(MAJOR, paths_cut=True)), ())

    listing, lines = gather(SETTINGS, "maintainer", (REPO, OTHER), read, 1000)
    assert listing == Listing(
        1000,
        {
            "o/n": (Leftover("o/n", 9, "no auto-merge"), Leftover("o/n", 11, "major", True)),
            "o/other": None,
        },
    )
    assert lines == [
        {
            "event": "poll",
            "status": "updates-unread",
            "repo": "o/other",
            "error": "unexpected answer from GitHub: KeyError",
        }
    ]


def test_the_list_survives_the_file_and_a_damaged_file_reads_as_none(tmp_path: Path) -> None:
    path = tmp_path / "updates.json"
    assert load(path) is None
    listing = Listing(1000, {"o/n": (Leftover("o/n", 11, "major", True),), "o/other": None})
    save(path, listing)
    assert load(path) == listing
    later = json.dumps({"version": 2, "at": 1000, "repos": {}})
    for damaged in ("{", later, json.dumps({"version": 1, "at": "x"})):
        path.write_text(damaged)
        assert load(path) is None


def test_the_list_is_due_again_after_an_hour() -> None:
    listing = Listing(1000, {})
    assert [stale(listing, now) for now in (1000, 4599, 4600)] == [False, False, True]
    assert stale(None, 0)


def applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replies: list[bytes]
) -> tuple[int, list[str]]:
    (tmp_path / "poll.toml").write_text(CONFIG)
    (tmp_path / "updates.toml").write_text('bots = ["dependabot"]\n')
    queries: list[str] = []

    def opened(request: urllib.request.Request, timeout: float) -> object:
        queries.append(json.loads(request.data)["query"])  # type: ignore[arg-type]
        return closing(io.BytesIO(replies[min(len(queries), len(replies)) - 1]))

    monkeypatch.setattr(urllib.request, "urlopen", opened)
    monkeypatch.setenv("GH_TOKEN_O", "secret")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    args = ["poll", "--apply", "--config", str(tmp_path / "poll.toml")]
    return main([*args, "--state-dir", str(tmp_path / "state")]), queries


def test_the_scheduled_poll_keeps_the_list_and_refreshes_it_hourly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    code, queries = applied(tmp_path, monkeypatch, [answer()])
    assert (code, len(queries)) == (0, 2)
    path = tmp_path / "state/updates.json"
    assert load(path) == Listing(1000, {"o/n": (Leftover("o/n", 9, "major"),)})
    clock[0] = 4000.0
    assert applied(tmp_path, monkeypatch, [answer()]) == (0, queries[:1])
    assert load(path) == Listing(1000, {"o/n": (Leftover("o/n", 9, "major"),)})
    clock[0] = 4700.0
    code, queries = applied(tmp_path, monkeypatch, [answer()])
    assert (code, len(queries)) == (0, 2)
    assert load(path) == Listing(4700, {"o/n": (Leftover("o/n", 9, "major"),)})


def test_an_update_answer_the_poll_cannot_read_does_not_fail_the_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = json.dumps({"errors": [{"message": "files"}], "data": None}).encode()
    code, queries = applied(tmp_path, monkeypatch, [answer(), broken])
    assert (code, len(queries)) == (0, 2)
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(line["status"], line.get("repo")) for line in lines] == [
        ("baseline", "o/n"),
        ("updates-unread", "o/n"),
    ]
    listing = load(tmp_path / "state/updates.json")
    assert listing is not None and listing.repos == {"o/n": None}
    assert (tmp_path / "state/poll.json").exists()


def test_the_list_is_left_alone_when_the_poll_has_no_time_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "POLL_SECONDS", 0)
    code, queries = applied(tmp_path, monkeypatch, [answer()])
    assert (code, queries) == (0, [])
    assert load(tmp_path / "state/updates.json") is None
