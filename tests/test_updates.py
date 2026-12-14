import io
import json
import urllib.request
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from slimemold import cli
from slimemold.cli import main
from slimemold.poll import Pull, Repo, Snapshot
from slimemold.updates import Leftover, Settings, leftovers, load_settings, major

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
    "case", [(False, False, False), (True, False, True), (True, True, False), (False, True, False)]
)
def test_only_the_enabled_preview_asks_github_for_update_fields(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[bool, bool, bool],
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
    assert ["files(" in query for query in queries] == [asks_for_files]
    kinds = [json.loads(line).get("kind") for line in capsys.readouterr().out.splitlines()]
    assert kinds.count("update") == int(asks_for_files)
